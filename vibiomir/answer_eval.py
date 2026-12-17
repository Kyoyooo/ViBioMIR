"""Answer evaluation on the silver dev set: grounded answers, per-sentence support
checks by an LLM judge, answer relevance, RAGAS-style metrics and the first layer
at which each question fails (retrieval, context budget, abstention, faithfulness,
relevance).

Inputs come from devset.py (benchmark.json) and rag.py (retrieval + generation).
Judgments are model labels; calibrate them against the human review sample.
"""
import argparse
from collections import Counter
from functools import partial
import json
from pathlib import Path
import threading

from .devset import append_jsonl, parse_json, read_jsonl, run_concurrent, squash
from .io import write_json
from .agent import build_graph, run_agent
from .rag import CITATION, DenseRetriever, answer, chat
from .retrieval_contracts import require
from .review_common import write_csv

VERDICTS = ('supported', 'partial', 'unsupported')
LAYERS = ('retrieval_miss', 'context_budget', 'wrong_abstain', 'unfaithful', 'off_topic', 'correct_abstain', 'ok')


def gold_keys(query):
    return {(c['doc_id'], squash(c['chunk_text'])) for c in query['relevant_chunks']}


def claim_messages(question, claim, evidence):
    blocks = '\n\n'.join(f'[{n}]\n{text}' for n, text in evidence)
    user = (
        f'Câu hỏi của người dùng: {question}\n\nBằng chứng được trích dẫn:\n"""\n{blocks}\n"""\n\n'
        f'Câu khẳng định trong câu trả lời: {claim}\n\n'
        'Bằng chứng có hỗ trợ câu khẳng định không? Đánh giá theo nội dung, kể cả khi bằng chứng khác ngôn ngữ:\n'
        'supported = mọi thông tin trong câu đều có trong bằng chứng\n'
        'partial = chỉ một phần có trong bằng chứng\n'
        'unsupported = không có trong bằng chứng hoặc mâu thuẫn với bằng chứng\n\n'
        'Chỉ trả về JSON: {"verdict": "supported" hoặc "partial" hoặc "unsupported", "reason": "một câu ngắn tiếng Việt"}'
    )
    return [{'role': 'system', 'content': 'Bạn kiểm tra câu trả lời y sinh có bám đúng bằng chứng hay không.'},
            {'role': 'user', 'content': user}]


def relevance_messages(question, text):
    user = (
        f'Câu hỏi: {question}\n\nCâu trả lời:\n"""\n{text}\n"""\n\n'
        'Câu trả lời có đáp đúng trọng tâm câu hỏi không? Không xét câu trả lời đúng hay sai về y khoa:\n'
        '2 = trả lời trọng tâm câu hỏi\n1 = chỉ trả lời một phần hoặc lan man\n0 = không trả lời câu hỏi\n\n'
        'Chỉ trả về JSON: {"label": 0 hoặc 1 hoặc 2, "reason": "một câu ngắn tiếng Việt"}'
    )
    return [{'role': 'system', 'content': 'Bạn đánh giá câu trả lời có đúng trọng tâm câu hỏi hay không.'},
            {'role': 'user', 'content': user}]


def check_verdict(output):
    require(output.get('verdict') in VERDICTS, 'Unknown claim verdict')
    return {'verdict': output['verdict'], 'reason': str(output.get('reason', ''))[:500]}


def claim_tasks(record):
    """Cited sentences go to the judge; uncited ones are already unsupported by rule."""
    if record['abstained']:
        return []
    return [(record['id'], index, sentence) for index, sentence in enumerate(record['sentences']) if sentence['citations']]


def claim_text(sentence):
    return CITATION.sub('', sentence['text']).strip()


def question_report(query, record, verdicts, relevance):
    """Metrics for one answer and the first layer where it fails."""
    gold = gold_keys(query)
    retrieved = [(e['doc_id'], squash(e['text'])) for e in record['retrieved']]
    shown = [(e['doc_id'], squash(e['text'])) for e in record['evidence']]
    claims = [] if record['abstained'] else [
        verdicts.get(i, 'missing') if s['citations'] else 'uncited' for i, s in enumerate(record['sentences'])]
    supported = sum(v == 'supported' for v in claims)
    bad = sum(v in ('unsupported', 'uncited') for v in claims)
    gold_retrieved, gold_shown = any(k in gold for k in retrieved), any(k in gold for k in shown)
    if not gold_retrieved:
        layer = 'correct_abstain' if record['abstained'] else 'retrieval_miss'
    elif not gold_shown:
        layer = 'context_budget'
    elif record['abstained']:
        layer = 'wrong_abstain'
    elif bad:
        layer = 'unfaithful'
    elif relevance == 0:
        layer = 'off_topic'
    else:
        layer = 'ok'
    return {'id': query['id'], 'layer': layer, 'abstained': record['abstained'],
            'gold_retrieved': gold_retrieved, 'gold_shown': gold_shown,
            'context_precision': sum(k in gold for k in shown) / len(shown) if shown else 0.0,
            'claims': len(claims), 'faithfulness': supported / len(claims) if claims else None,
            'partial_claims': sum(v == 'partial' for v in claims), 'unsupported_claims': bad,
            'unjudged_claims': sum(v == 'missing' for v in claims),
            'invalid_citations': len(record['invalid_citations']), 'answer_relevance': relevance,
            'latency_seconds': record['latency_seconds'], 'total_tokens': record.get('usage', {}).get('total_tokens')}


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def percentile(values, p):
    values = sorted(v for v in values if v is not None)
    return values[min(len(values) - 1, round(p * (len(values) - 1)))] if values else None


def summarize(rows):
    answered = [r for r in rows if not r['abstained']]
    return {
        'questions': len(rows),
        'context_recall_retrieved': mean([r['gold_retrieved'] for r in rows]),
        'context_recall_shown': mean([r['gold_shown'] for r in rows]),
        'context_precision_shown': mean([r['context_precision'] for r in rows]),
        'abstention_rate': mean([r['abstained'] for r in rows]),
        'faithfulness': mean([r['faithfulness'] for r in answered]),
        'hallucination_rate': mean([r['unsupported_claims'] > 0 for r in answered]),
        'answers_with_invalid_citations': mean([r['invalid_citations'] > 0 for r in answered]),
        'answer_relevance': mean([None if r['answer_relevance'] is None else r['answer_relevance'] / 2 for r in answered]),
        'latency_p50_seconds': percentile([r['latency_seconds'] for r in rows], 0.5),
        'latency_p95_seconds': percentile([r['latency_seconds'] for r in rows], 0.95),
        'layers': {layer: sum(r['layer'] == layer for r in rows) for layer in LAYERS},
        'unjudged_claims': sum(r['unjudged_claims'] for r in rows),
    }


def build_report(benchmark, records, claims, relevance, split):
    queries = {q['id']: q for q in benchmark['queries'] if q['split'] == split}
    verdicts = {}
    for c in claims:
        verdicts.setdefault(c['id'], {})[c['sentence']] = c['verdict']
    labels = {r['id']: r['label'] for r in relevance}
    rows = [question_report(queries[r['id']], r, verdicts.get(r['id'], {}), labels.get(r['id'])) for r in records if r['id'] in queries]
    slices = {}
    for dimension in ('gold_languages', 'intent'):
        groups = {}
        for row in rows:
            for label in queries[row['id']].get(dimension) or ['unknown']:
                groups.setdefault(label, []).append(row)
        slices[dimension] = {label: summarize(group) for label, group in sorted(groups.items())}
    return {'split': split, 'label_source': 'LLM judge; calibrate with the human review sample',
            'overall': summarize(rows), 'slices': slices, 'per_question': rows}


def ragas_rows(benchmark, records):
    """Column names used by the ragas library (question/answer/contexts/ground_truths)."""
    queries = {q['id']: q for q in benchmark['queries']}
    return [{'question': r['question'], 'answer': r['answer'], 'contexts': [e['text'] for e in r['evidence']],
             'ground_truths': [c['chunk_text'] for c in queries[r['id']]['relevant_chunks']]} for r in records]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work-dir', type=Path, default=Path('runs/devset'))
    parser.add_argument('--split', choices=['train', 'dev', 'holdout'], default='dev')
    parser.add_argument('--tag', default='', help='Run name added to file names, e.g. rag or agent')
    parser.add_argument('--vector-dir', type=Path, default=Path('artifacts/dense_stage8_bge_structure/merged'))
    parser.add_argument('--index-dir', type=Path, default=Path('artifacts/dense_stage8_bge_structure/index_ivfpq'))
    parser.add_argument('--chunk-dir', type=Path, default=Path('artifacts/chunks_stage5_full_structure'))
    parser.add_argument('--model-cache', type=Path, default=Path('artifacts/stage10_models'))
    commands = parser.add_subparsers(dest='command', required=True)
    generate = commands.add_parser('answer', help='CPU retrieval, then grounded answers from the LLM')
    generate.add_argument('--top-k', type=int, default=8)
    generate.add_argument('--max-chars', type=int, default=12000)
    generate.add_argument('--agent', action='store_true', help='Use the LangGraph agent (facets, retry) instead of one retrieve+answer')
    judge = commands.add_parser('judge', help='LLM: per-sentence support and answer relevance')
    for command in (generate, judge):
        command.add_argument('--llm-url', default='http://localhost:8000/v1')
        command.add_argument('--model', default='Qwen/Qwen2.5-7B-Instruct-AWQ')
        command.add_argument('--api-key', default='EMPTY')
        command.add_argument('--workers', type=int, default=8)
    commands.add_parser('report', help='Metrics, failure layers, failure CSV and a ragas-format export')
    args = parser.parse_args(argv)
    work, split = args.work_dir, args.split
    suffix = f'_{args.tag}' if args.tag else ''
    benchmark = json.loads((work / 'benchmark.json').read_text(encoding='utf-8'))
    queries = [q for q in benchmark['queries'] if q['split'] == split]
    require(queries, f'No {split} questions in benchmark.json')
    paths = {name: work / f'{name}_{split}{suffix}.jsonl' for name in ('contexts', 'answers', 'claims', 'relevance')}

    if args.command == 'answer' and args.agent:
        llm = partial(chat, args.llm_url, args.model, api_key=args.api_key)
        retriever, lock = DenseRetriever(args.vector_dir, args.index_dir, args.chunk_dir, args.model_cache), threading.Lock()

        def search(text, top_k):
            with lock:  # one CPU encoder and SQLite reader; LLM calls stay concurrent
                return retriever.search(text, top_k=top_k)
        graph = build_graph(llm, search, analysis_llm=partial(llm, response_format={'type': 'json_object'}),
                            top_k=args.top_k, max_chars=args.max_chars)
        done = {a['id'] for a in read_jsonl(paths['answers'])}
        failed = run_concurrent([q for q in queries if q['id'] not in done],
                                lambda q: {'id': q['id'], 'model': args.model, 'mode': 'agent', **run_agent(graph, q['query'])},
                                paths['answers'], args.workers)
        print(json.dumps({'answers': len(read_jsonl(paths['answers'])), 'failed': failed}))
    elif args.command == 'answer':
        llm = partial(chat, args.llm_url, args.model, api_key=args.api_key)
        have = {c['id'] for c in read_jsonl(paths['contexts'])}
        if any(q['id'] not in have for q in queries):
            retriever = DenseRetriever(args.vector_dir, args.index_dir, args.chunk_dir, args.model_cache)
            for q in queries:
                if q['id'] not in have:
                    append_jsonl(paths['contexts'], [{'id': q['id'], 'top_k': args.top_k,
                                                      'retrieved': retriever.search(q['query'], top_k=args.top_k)}])
        contexts = {c['id']: c['retrieved'] for c in read_jsonl(paths['contexts'])}
        done = {a['id'] for a in read_jsonl(paths['answers'])}

        def work_item(q):
            result = answer(q['query'], contexts[q['id']], llm, max_chars=args.max_chars)
            return {'id': q['id'], 'model': args.model, 'retrieved': contexts[q['id']], **result}
        failed = run_concurrent([q for q in queries if q['id'] not in done], work_item, paths['answers'], args.workers)
        print(json.dumps({'answers': len(read_jsonl(paths['answers'])), 'failed': failed}))
    elif args.command == 'judge':
        llm = partial(chat, args.llm_url, args.model, api_key=args.api_key, max_tokens=256,
                      response_format={'type': 'json_object'})
        records = {r['id']: r for r in read_jsonl(paths['answers'])}
        done = {(c['id'], c['sentence']) for c in read_jsonl(paths['claims'])}
        tasks = [t for r in records.values() for t in claim_tasks(r) if (t[0], t[1]) not in done]

        def claim_item(task):
            query_id, index, sentence = task
            record = records[query_id]
            evidence = [(n, record['evidence'][n - 1]['text']) for n in sentence['citations']]
            text, _ = llm(claim_messages(record['question'], claim_text(sentence), evidence))
            return {'id': query_id, 'sentence': index, 'model': args.model, **check_verdict(parse_json(text))}
        failed = run_concurrent(tasks, claim_item, paths['claims'], args.workers)
        rated = {r['id'] for r in read_jsonl(paths['relevance'])}

        def relevance_item(record):
            text, _ = llm(relevance_messages(record['question'], record['answer']))
            output = parse_json(text)
            require(output.get('label') in (0, 1, 2) and type(output.get('label')) is int, 'Relevance label must be 0, 1 or 2')
            return {'id': record['id'], 'model': args.model, 'label': output['label'], 'reason': str(output.get('reason', ''))[:500]}
        failed += run_concurrent([r for r in records.values() if not r['abstained'] and r['id'] not in rated],
                                 relevance_item, paths['relevance'], args.workers)
        print(json.dumps({'claims': Counter(c['verdict'] for c in read_jsonl(paths['claims'])), 'failed': failed}))
    else:
        records = read_jsonl(paths['answers'])
        require(records, 'Run the answer step first')
        report = build_report(benchmark, records, read_jsonl(paths['claims']), read_jsonl(paths['relevance']), split)
        write_json(work / f'ANSWER_REPORT_{split}{suffix}.json', report)
        texts = {r['id']: r for r in records}
        failures = [{'id': row['id'], 'layer': row['layer'], 'question': texts[row['id']]['question'],
                     'answer': texts[row['id']]['answer'], 'faithfulness': row['faithfulness'],
                     'answer_relevance': row['answer_relevance']} for row in report['per_question'] if row['layer'] != 'ok']
        write_csv(work / f'answer_failures_{split}{suffix}.csv', ['id', 'layer', 'question', 'answer', 'faithfulness', 'answer_relevance'], failures)
        ragas = work / f'ragas_{split}{suffix}.jsonl'
        ragas.unlink(missing_ok=True)
        append_jsonl(ragas, ragas_rows(benchmark, records))
        print(json.dumps(report['overall'], indent=2))


if __name__ == '__main__':
    main()
