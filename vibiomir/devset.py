"""Silver dev set: LLM-written Vietnamese questions from sampled corpus chunks,
LLM-as-a-judge relevance over the retrieved pool, a blind human review sample
with agreement, and baseline scoring with retrieval_evaluation.

Every label here is a model judgment (human_reviewed=false) until people review
it. Official queries are used only as writing-style examples in the prompt.
Each step writes JSONL and skips work already saved, so a run can resume.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from functools import partial
import hashlib
import json
from pathlib import Path
import random
import re

from .io import write_json
from .rag import ChunkStore, DenseRetriever, chat
from .retrieval_contracts import require
from .retrieval_evaluation import score
from .review_common import write_csv

LANGUAGE_SHARES = {'vi_diacritics': 0.6, 'cjk_likely_zh': 0.3, 'mixed_script': 0.1}
LANGUAGE_CODES = {'vi_diacritics': 'vi', 'cjk_likely_zh': 'zh', 'mixed_script': 'mixed'}
INTENTS = ('definition', 'symptoms', 'diagnosis', 'treatment', 'drugs_doses', 'prevention', 'prognosis', 'other')
SPLITS = (('train', 6), ('dev', 2), ('holdout', 2))


def read_jsonl(path):
    path = Path(path)
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()] if path.exists() else []


def append_jsonl(path, rows):
    with Path(path).open('a', encoding='utf-8') as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')


def parse_json(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        found = re.search(r'\{.*\}', text, re.S)
        require(found is not None, 'LLM output has no JSON object')
        return json.loads(found.group(0))


def squash(text):
    return ' '.join(text.split())


def sample_seeds(store, total_rows, count, seed, *, min_tokens=80, max_tokens=512, oversample=3):
    """Language-stratified random chunks; rows are read in batch order, kept in draw order."""
    rng = random.Random(seed)
    quotas = {language: round(count * share) for language, share in LANGUAGE_SHARES.items()}
    drawn, seen = {language: [] for language in quotas}, set()
    for _ in range(count * 20000):
        if all(len(drawn[k]) >= quotas[k] * oversample for k in quotas):
            break
        row = rng.randrange(total_rows)
        if row in seen:
            continue
        seen.add(row)
        language, _ = store.row(row)
        if language in drawn and len(drawn[language]) < quotas[language] * oversample:
            drawn[language].append(row)
    order = {row: n for rows in drawn.values() for n, row in enumerate(rows)}
    chunks = {row: store.chunk(row) for row in sorted(order)}
    seeds = []
    for language, rows in drawn.items():
        eligible = [row for row in rows if min_tokens <= chunks[row]['token_count'] <= max_tokens]
        require(len(eligible) >= quotas[language], f'Too few eligible {language} chunks; raise oversample')
        for row in eligible[:quotas[language]]:
            chunk = chunks[row]
            seeds.append({'seed_id': chunk['chunk_id'], 'row_id': row, 'doc_id': chunk['doc_id'],
                          'language': LANGUAGE_CODES[language], 'token_count': chunk['token_count'], 'text': chunk['chunk_text']})
    return seeds


def generation_messages(passage, style_examples):
    examples = '\n'.join(f'- {squash(q)}' for q in style_examples)
    user = (
        'Đoạn tài liệu (có thể bằng tiếng Việt, tiếng Anh hoặc tiếng Trung):\n'
        f'"""\n{passage}\n"""\n\n'
        'Hãy viết MỘT câu hỏi tiếng Việt mà một người dùng thật có thể hỏi và đoạn tài liệu trên trả lời được.\n'
        'Tham khảo cách viết của các câu hỏi thật sau, chỉ học cách viết, không lấy nội dung:\n'
        f'{examples}\n\n'
        'Yêu cầu:\n'
        '- Không chép nguyên văn cụm dài từ đoạn tài liệu; diễn đạt tự nhiên như người hỏi.\n'
        '- Giữ đúng chi tiết y khoa: tên bệnh, thuốc, số đo, đối tượng, phủ định.\n'
        '- Nếu đoạn tài liệu không đủ nội dung y khoa để hỏi (quảng cáo, menu, danh sách liên kết, quá ít thông tin) '
        'thì đặt "usable": false.\n\n'
        'Chỉ trả về JSON: {"usable": true hoặc false, "question": "...", '
        f'"intent": một trong {list(INTENTS)}, '
        '"answer_quote": "trích NGUYÊN VĂN một đoạn ngắn trong tài liệu trả lời câu hỏi"}'
    )
    return [{'role': 'system', 'content': 'Bạn tạo dữ liệu đánh giá cho hệ thống tra cứu tài liệu y sinh.'},
            {'role': 'user', 'content': user}]


def check_generation(seed, output):
    """Status 'ok' only if the quote really occurs in the passage, so the question is answerable from it."""
    if output.get('usable') is not True:
        return {'status': 'unusable'}
    question, quote = output.get('question'), output.get('answer_quote')
    if not (isinstance(question, str) and 10 <= len(question.strip()) <= 1500):
        return {'status': 'bad_question'}
    if not (isinstance(quote, str) and quote.strip() and squash(quote) in squash(seed['text'])):
        return {'status': 'quote_not_in_passage'}
    intent = output.get('intent') if output.get('intent') in INTENTS else 'other'
    return {'status': 'ok', 'question': question.strip(), 'intent': intent, 'answer_quote': quote.strip()}


def judge_messages(question, passage):
    user = (
        f'Câu hỏi: {question}\n\nĐoạn tài liệu:\n"""\n{passage}\n"""\n\n'
        'Đánh giá đoạn tài liệu giúp trả lời câu hỏi đến mức nào, theo nội dung, kể cả khi khác ngôn ngữ:\n'
        '2 = trả lời trực tiếp ý chính của câu hỏi\n'
        '1 = cùng chủ đề hoặc chỉ trả lời một phần\n'
        '0 = không liên quan, hoặc chỉ trùng từ khóa\n\n'
        'Chỉ trả về JSON: {"label": 0 hoặc 1 hoặc 2, "reason": "một câu ngắn tiếng Việt"}'
    )
    return [{'role': 'system', 'content': 'Bạn là người đánh giá độ liên quan cho hệ thống tra cứu tài liệu y sinh.'},
            {'role': 'user', 'content': user}]


def check_judgment(output):
    label = output.get('label')
    require(label in (0, 1, 2) and type(label) is int, 'Judge label must be 0, 1 or 2')
    return {'label': label, 'reason': str(output.get('reason', ''))[:500]}


def run_concurrent(tasks, work, output, workers):
    """Append each finished result at once; a failed task is reported and retried on the next run."""
    failed = Counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, task): task for task in tasks}
        for done, future in enumerate(as_completed(futures), 1):
            try:
                row = future.result()
            except Exception as exc:  # network, JSON or validation error: keep going, rerun resumes
                failed[type(exc).__name__] += 1
                continue
            append_jsonl(output, [row])
            if done % 25 == 0 or done == len(futures):
                print(json.dumps({'done': done, 'total': len(futures), 'failed': dict(failed)}), flush=True)
    return failed


def split_of(doc_id):
    bucket, total = int(hashlib.sha256(str(doc_id).encode()).hexdigest(), 16) % 10, 0
    for name, size in SPLITS:
        total += size
        if bucket < total:
            return name


def compile_benchmark(questions, pools, judgments, *, generator=None, judge=None):
    """Keep a question only if the judge confirms its own seed passage (label 2) and the whole pool is judged."""
    labels = {(j['seed_id'], j['chunk_id']): j['label'] for j in judgments}
    pools = {p['seed_id']: p['pool'] for p in pools}
    queries, dropped = [], Counter()
    for q in sorted((q for q in questions if q['status'] == 'ok'), key=lambda q: q['seed_id']):
        pool = pools.get(q['seed_id'])
        if pool is None or any((q['seed_id'], c['chunk_id']) not in labels for c in pool):
            dropped['not_fully_judged'] += 1
            continue
        if labels[(q['seed_id'], q['seed_id'])] != 2:
            dropped['seed_not_confirmed'] += 1
            continue
        relevant = [c for c in pool if labels[(q['seed_id'], c['chunk_id'])] == 2]
        queries.append({'id': len(queries) + 1, 'query': q['question'], 'split': split_of(q['doc_id']),
                        'case_group': str(q['doc_id']), 'seed_chunk_id': q['seed_id'],
                        'relevant_docs': list(dict.fromkeys(c['doc_id'] for c in relevant)),
                        'relevant_chunks': [{'doc_id': c['doc_id'], 'chunk_text': c['text']} for c in relevant],
                        'judged_docs': list(dict.fromkeys(c['doc_id'] for c in pool)),
                        'gold_languages': [q['language']], 'intent': [q['intent']], 'tags': [f"source:{q['language']}"]})
    return {'schema': 'vibiomir-silver-v1', 'human_reviewed': False,
            'label_source': {'generator': generator, 'judge': judge, 'pool': 'BGE-M3 IVF-PQ top-k + seed chunk'},
            'splits': dict(Counter(q['split'] for q in queries)), 'dropped': dict(dropped), 'queries': queries}


def review_sample(questions, pools, judgments, count, seed, split='dev'):
    """Blind sample stratified by judge label; the judge's labels are returned separately."""
    by_seed = {q['seed_id']: q for q in questions if q['status'] == 'ok' and split_of(q['doc_id']) == split}
    texts = {(p['seed_id'], c['chunk_id']): c['text'] for p in pools for c in p['pool']}
    groups = {}
    for j in judgments:
        if j['seed_id'] in by_seed:
            groups.setdefault(j['label'], []).append(j)
    rng, chosen = random.Random(seed), []
    for label in sorted(groups):
        rng.shuffle(groups[label])
        chosen += groups[label][:count // len(groups)]
    rng.shuffle(chosen)
    rows = [{'pair_id': f"{j['seed_id']}|{j['chunk_id']}", 'question': by_seed[j['seed_id']]['question'],
             'passage': texts[(j['seed_id'], j['chunk_id'])], 'human_label': '', 'human_note': ''} for j in chosen]
    key = {f"{j['seed_id']}|{j['chunk_id']}": j['label'] for j in chosen}
    return rows, key


def cohen_kappa(left, right):
    require(len(left) == len(right) and left, 'Need paired labels')
    n, categories = len(left), sorted(set(left) | set(right))
    observed = sum(a == b for a, b in zip(left, right)) / n
    expected = sum((left.count(c) / n) * (right.count(c) / n) for c in categories)
    return 1.0 if expected == 1 else (observed - expected) / (1 - expected)


def agreement(review_csv, key):
    with Path(review_csv).open(encoding='utf-8') as stream:
        rows = [r for r in csv.DictReader(stream) if r['human_label'].strip()]
    require(rows, 'No human labels filled in yet')
    human = [int(r['human_label']) for r in rows]
    judge = [key[r['pair_id']] for r in rows]
    require(all(label in (0, 1, 2) for label in human), 'human_label must be 0, 1 or 2')
    binary = lambda labels: [int(label == 2) for label in labels]
    return {'pairs': len(rows), 'exact_agreement': sum(a == b for a, b in zip(human, judge)) / len(rows),
            'kappa_3_class': cohen_kappa(human, judge), 'kappa_relevant_vs_not': cohen_kappa(binary(human), binary(judge)),
            'confusion_human_by_judge': {f'{h}->{j}': c for (h, j), c in sorted(Counter(zip(human, judge)).items())}}


def predictions(retriever, queries, top_k):
    rows = []
    for q in queries:
        hits = retriever.search(q['query'], top_k=top_k)
        rows.append({'id': q['id'], 'relevant_docs': list(dict.fromkeys(h['doc_id'] for h in hits)),
                     'relevant_chunks': [{'doc_id': h['doc_id'], 'chunk_text': h['text']} for h in hits]})
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work-dir', type=Path, default=Path('runs/devset'))
    parser.add_argument('--vector-dir', type=Path, default=Path('artifacts/dense_stage8_bge_structure/merged'))
    parser.add_argument('--index-dir', type=Path, default=Path('artifacts/dense_stage8_bge_structure/index_ivfpq'))
    parser.add_argument('--chunk-dir', type=Path, default=Path('artifacts/chunks_stage5_full_structure'))
    parser.add_argument('--model-cache', type=Path, default=Path('artifacts/stage10_models'))
    commands = parser.add_subparsers(dest='command', required=True)
    sample = commands.add_parser('sample', help='CPU: language-stratified seed chunks')
    sample.add_argument('--count', type=int, default=600)
    sample.add_argument('--seed', type=int, default=270126)
    generate = commands.add_parser('generate', help='LLM: one Vietnamese question per seed')
    generate.add_argument('--queries', type=Path, default=Path('Data/official/ViBioMIR/query.parquet'))
    retrieve = commands.add_parser('retrieve', help='CPU: retrieval pools only (when the LLM steps run on Colab)')
    judge = commands.add_parser('judge', help='CPU retrieval pool, then LLM relevance labels')
    for command in (retrieve, judge):
        command.add_argument('--top-k', type=int, default=10)
    for command in (generate, judge):
        command.add_argument('--llm-url', default='http://localhost:8000/v1')
        command.add_argument('--model', default='Qwen/Qwen2.5-7B-Instruct-AWQ')
        command.add_argument('--api-key', default='EMPTY')
        command.add_argument('--workers', type=int, default=8, help='Concurrent requests; vLLM batches them')
    commands.add_parser('compile', help='Write benchmark.json for retrieval_evaluation')
    review = commands.add_parser('review', help='Blind CSV for human labels, or agreement once filled')
    review.add_argument('--count', type=int, default=60)
    review.add_argument('--seed', type=int, default=270126)
    review.add_argument('--agreement', action='store_true', help='Compare filled review.csv with the judge')
    evaluate = commands.add_parser('evaluate', help='Score the live dense retriever on one split')
    evaluate.add_argument('--split', choices=['train', 'dev', 'holdout'], default='dev')
    evaluate.add_argument('--top-k', type=int, default=10)
    args = parser.parse_args(argv)
    work = args.work_dir
    work.mkdir(parents=True, exist_ok=True)
    paths = {name: work / f'{name}.jsonl' for name in ('seeds', 'questions', 'pools', 'judgments')}
    retriever = lambda: DenseRetriever(args.vector_dir, args.index_dir, args.chunk_dir, args.model_cache)

    def build_pools():
        """Top-k dense hits per confirmed question, plus the seed chunk; only questions without a pool."""
        seeds = {s['seed_id']: s for s in read_jsonl(paths['seeds'])}
        questions = {q['seed_id']: q for q in read_jsonl(paths['questions']) if q['status'] == 'ok'}
        missing = sorted(set(questions) - {p['seed_id'] for p in read_jsonl(paths['pools'])})
        if missing:
            require(args.index_dir.exists(), 'pools.jsonl lacks some questions; run devset retrieve locally and upload pools.jsonl')
            search = retriever()
            for seed_id in missing:
                hits = search.search(questions[seed_id]['question'], top_k=args.top_k)
                seed = seeds[seed_id]
                if all(h['chunk_id'] != seed_id for h in hits):
                    hits.append({'chunk_id': seed_id, 'doc_id': seed['doc_id'], 'text': seed['text'], 'score': None})
                append_jsonl(paths['pools'], [{'seed_id': seed_id, 'top_k': args.top_k, 'pool': hits}])
        return questions, len(missing)

    if args.command == 'sample':
        require(not paths['seeds'].exists(), f"{paths['seeds']} exists; use a new --work-dir")
        store = ChunkStore(args.vector_dir, args.chunk_dir)
        total = store.db.execute('SELECT COUNT(*) FROM chunks').fetchone()[0]
        seeds = sample_seeds(store, total, args.count, args.seed)
        append_jsonl(paths['seeds'], seeds)
        print(json.dumps({'seeds': len(seeds), 'languages': Counter(s['language'] for s in seeds)}))
    elif args.command == 'retrieve':
        questions, added = build_pools()
        print(json.dumps({'questions': len(questions), 'new_pools': added, 'pools': str(paths['pools'])}))
    elif args.command in ('generate', 'judge'):
        llm = partial(chat, args.llm_url, args.model, api_key=args.api_key, max_tokens=512,
                      response_format={'type': 'json_object'})
        if args.command == 'generate':
            import pyarrow.parquet as pq
            style = [row['query'] for row in pq.read_table(args.queries, columns=['query']).to_pylist()]
            done = {q['seed_id'] for q in read_jsonl(paths['questions'])}

            def work_item(seed):
                rng = random.Random(seed['seed_id'])
                text, _ = llm(generation_messages(seed['text'], rng.sample(style, 3)))
                return {'seed_id': seed['seed_id'], 'doc_id': seed['doc_id'], 'language': seed['language'],
                        'model': args.model, **check_generation(seed, parse_json(text))}
            tasks = [s for s in read_jsonl(paths['seeds']) if s['seed_id'] not in done]
            failed = run_concurrent(tasks, work_item, paths['questions'], args.workers)
            print(json.dumps({'status': Counter(q['status'] for q in read_jsonl(paths['questions'])), 'failed': failed}))
        else:
            questions, _ = build_pools()
            done = {(j['seed_id'], j['chunk_id']) for j in read_jsonl(paths['judgments'])}
            tasks = [(p['seed_id'], c) for p in read_jsonl(paths['pools']) for c in p['pool']
                     if (p['seed_id'], c['chunk_id']) not in done]

            def work_item(task):
                seed_id, chunk = task
                text, _ = llm(judge_messages(questions[seed_id]['question'], chunk['text']))
                return {'seed_id': seed_id, 'chunk_id': chunk['chunk_id'], 'doc_id': chunk['doc_id'],
                        'model': args.model, **check_judgment(parse_json(text))}
            failed = run_concurrent(tasks, work_item, paths['judgments'], args.workers)
            print(json.dumps({'labels': Counter(j['label'] for j in read_jsonl(paths['judgments'])), 'failed': failed}))
    elif args.command == 'compile':
        questions, judgments = read_jsonl(paths['questions']), read_jsonl(paths['judgments'])
        models = lambda rows: sorted({r['model'] for r in rows})
        benchmark = compile_benchmark(questions, read_jsonl(paths['pools']), judgments,
                                      generator=models(questions), judge=models(judgments))
        write_json(work / 'benchmark.json', benchmark)
        print(json.dumps({k: benchmark[k] for k in ('splits', 'dropped')}))
    elif args.command == 'review':
        questions, pools, judgments = (read_jsonl(paths[k]) for k in ('questions', 'pools', 'judgments'))
        if args.agreement:
            key = json.loads((work / 'review_key.json').read_text(encoding='utf-8'))
            report = agreement(work / 'review.csv', key)
            write_json(work / 'AGREEMENT.json', report)
            print(json.dumps(report, indent=2))
        else:
            require(not (work / 'review.csv').exists(), 'review.csv exists; it may hold human labels')
            rows, key = review_sample(questions, pools, judgments, args.count, args.seed)
            require(rows, 'No judged dev pairs to review; finish judge first')
            write_json(work / 'review_key.json', key)
            write_csv(work / 'review.csv', ['pair_id', 'question', 'passage', 'human_label', 'human_note'], rows)
            print(json.dumps({'pairs': len(rows), 'file': str(work / 'review.csv')}))
    else:
        gold = json.loads((work / 'benchmark.json').read_text(encoding='utf-8'))
        selected = [q for q in gold['queries'] if q['split'] == args.split]
        predicted = predictions(retriever(), selected, args.top_k)
        report = score(gold, predicted, split=args.split, allow_unjudged_holdout=True)
        write_json(work / f'predictions_{args.split}.json', predicted)
        write_json(work / f'SCORES_{args.split}.json', report)
        print(json.dumps({'split': args.split, 'queries': report['queries'], 'macro': report['macro']}, indent=2))


if __name__ == '__main__':
    main()
