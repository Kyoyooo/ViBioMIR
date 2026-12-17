"""LLM query analysis that can only point into the original question.

The model returns the main topic, up to three facets (separate things being asked)
and constraints (population, negation, measurements, time, medication). Every value
must be an exact substring of the question; anything else is dropped and counted.
Facets become stage-9 compatible slices (id/start/end/text), so the query itself is
never rewritten.
"""
import argparse
from functools import partial
import json
from pathlib import Path

from .devset import parse_json, read_jsonl, run_concurrent
from .io import write_json
from .rag import chat
from .stage9_core import validate_facets

CONSTRAINTS = ('population', 'negation', 'measurement', 'time', 'medication')
EMPTY = {'main_topic': None, 'facets': [], 'constraints': {k: [] for k in CONSTRAINTS}, 'dropped': 0}


def analysis_messages(question):
    user = (
        f'Câu hỏi y khoa:\n"""\n{question}\n"""\n\n'
        'Phân tích câu hỏi. MỌI giá trị phải là cụm chép NGUYÊN VĂN từ câu hỏi, không viết lại, không thêm chữ.\n'
        '- main_topic: bệnh, triệu chứng hoặc vấn đề chính.\n'
        '- facets: chỉ khi câu hỏi hỏi nhiều điều khác nhau; mỗi facet là đoạn câu hỏi nêu một điều cần trả lời; tối đa 3; '
        'để rỗng nếu chỉ hỏi một điều.\n'
        '- constraints: population (tuổi, giới, mang thai, trẻ em, người thân), negation (cụm phủ định như "không bị"), '
        'measurement (số đo, kết quả xét nghiệm, liều, đơn vị), time (thời gian, diễn biến), medication (thuốc đang dùng).\n\n'
        'Chỉ trả về JSON: {"main_topic": "...", "facets": [{"text": "...", "aspect": "nhãn ngắn"}], '
        '"constraints": {"population": [], "negation": [], "measurement": [], "time": [], "medication": []}}'
    )
    return [{'role': 'system', 'content': 'Bạn phân tích câu hỏi y khoa tiếng Việt để hỗ trợ tra cứu tài liệu.'},
            {'role': 'user', 'content': user}]


def span(question, text):
    if not isinstance(text, str) or not text.strip():
        return None
    text = text.strip()
    start = question.find(text)
    return None if start < 0 else (start, start + len(text))


def check_analysis(question, output):
    """Keep only exact slices; whole-question or duplicate facets add nothing and are dropped."""
    dropped, facets = 0, []
    for item in (output.get('facets') or [])[:3]:
        found = span(question, item.get('text') if isinstance(item, dict) else None)
        if not found or found == (0, len(question)) or any((f['start'], f['end']) == found for f in facets):
            dropped += 1
            continue
        facets.append({'id': f'facet_{len(facets) + 1}', 'start': found[0], 'end': found[1],
                       'text': question[found[0]:found[1]], 'aspect': str(item.get('aspect', ''))[:80]})
    validate_facets(question, [{k: f[k] for k in ('id', 'start', 'end', 'text')} for f in facets])
    constraints = {}
    raw = output.get('constraints') if isinstance(output.get('constraints'), dict) else {}
    for kind in CONSTRAINTS:
        values = raw.get(kind) or []
        kept = [v.strip() for v in values if span(question, v)] if isinstance(values, list) else []
        dropped += (len(values) if isinstance(values, list) else 1) - len(kept)
        constraints[kind] = list(dict.fromkeys(kept))
    topic = output.get('main_topic')
    if topic is not None and not span(question, topic):
        topic, dropped = None, dropped + 1
    return {'main_topic': topic.strip() if topic else None, 'facets': facets, 'constraints': constraints, 'dropped': dropped}


def analyze_query(question, llm):
    text, _ = llm(analysis_messages(question))
    return check_analysis(question, parse_json(text))


def constraint_note(analysis):
    """Reminder for the generator; the values are quotes from the question, not new facts."""
    names = {'population': 'đối tượng', 'negation': 'phủ định', 'measurement': 'số đo/kết quả',
             'time': 'thời gian', 'medication': 'thuốc đang dùng'}
    parts = [f"{names[k]}: {'; '.join(v)}" for k, v in analysis['constraints'].items() if v]
    return ('Câu hỏi có các điều kiện cần tôn trọng — ' + ' | '.join(parts) + '.') if parts else None


def fuse(branches, *, k=60):
    """Reciprocal-rank fusion of (name, hits) lists; keeps which branches found each chunk."""
    merged = {}
    for name, hits in branches:
        for rank, hit in enumerate(hits, 1):
            item = merged.setdefault(hit['chunk_id'], {**hit, 'fused_score': 0.0, 'branches': []})
            item['fused_score'] += 1 / (k + rank)
            item['branches'].append(name)
    return sorted(merged.values(), key=lambda x: (-x['fused_score'], x['chunk_id']))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queries', type=Path, default=Path('Data/official/ViBioMIR/query.parquet'))
    parser.add_argument('--work-dir', type=Path, default=Path('runs/query_analysis'))
    parser.add_argument('--llm-url', default='http://localhost:8000/v1')
    parser.add_argument('--model', default='Qwen/Qwen2.5-7B-Instruct-AWQ')
    parser.add_argument('--api-key', default='EMPTY')
    parser.add_argument('--workers', type=int, default=8)
    args = parser.parse_args(argv)
    import pyarrow.parquet as pq
    queries = pq.read_table(args.queries, columns=['id', 'query']).to_pylist()
    args.work_dir.mkdir(parents=True, exist_ok=True)
    output = args.work_dir / 'analysis.jsonl'
    llm = partial(chat, args.llm_url, args.model, api_key=args.api_key, max_tokens=512, response_format={'type': 'json_object'})
    done = {row['id'] for row in read_jsonl(output)}
    failed = run_concurrent([q for q in queries if q['id'] not in done],
                            lambda q: {'id': q['id'], 'model': args.model, **analyze_query(q['query'], llm)}, output, args.workers)
    rows = sorted(read_jsonl(output), key=lambda r: r['id'])
    # Same shape stage9_pipeline.prepare(facets_file=...) reads.
    write_json(args.work_dir / 'facets.json', [{'id': r['id'], 'facets': [{k: f[k] for k in ('id', 'start', 'end', 'text')} for f in r['facets']]}
                                               for r in rows if r['facets']])
    print(json.dumps({'analyzed': len(rows), 'with_facets': sum(bool(r['facets']) for r in rows),
                      'with_negation': sum(bool(r['constraints']['negation']) for r in rows),
                      'dropped_values': sum(r['dropped'] for r in rows), 'failed': failed}))


if __name__ == '__main__':
    main()
