"""Labelled Vietnamese medical QA from Hugging Face as reranker training data.

- ViMedAQA (tmnam20/ViMedAQA, config "all"): question + the article paragraph that
  answers it (YouMed). Passage = title + paragraph, like retrieval_text in the corpus.
- ViHealthQA (tarudesu/ViHealthQA): patient question + the doctor's answer.

Neither card states a license; fine for research, check before other use.

build writes, per dataset, reranker_lora train rows (positive + BGE-M3 hard negatives
mined from the same split's passages) and a test benchmark + top-N candidates in the
formats `reranker_lora evaluate --benchmark --candidates-file` reads. Negatives skip the
top ranks and every passage from the same article/page, to avoid unlabelled positives.
"""
import argparse
import json
from pathlib import Path
import random

from .devset import append_jsonl, squash
from .io import write_json
from .retrieval_contracts import require

DATASETS = {
    'vimedaqa': {'path': 'tmnam20/ViMedAQA', 'config': 'all', 'splits': ('train', 'test'),
                 'passage': lambda r: f"{r['title'].strip()}\n{r['context'].strip()}", 'group': 'article_url'},
    'vihealthqa': {'path': 'tarudesu/ViHealthQA', 'config': None, 'splits': ('train', 'test'),
                   'passage': lambda r: r['answer'].strip(), 'group': 'link'},
}


def load_rows(name, split):
    from datasets import load_dataset
    spec = DATASETS[name]
    data = load_dataset(spec['path'], spec['config'], split=split)
    rows = [{'query': r['question'].strip(), 'passage': spec['passage'](r), 'group': r[spec['group']]} for r in data]
    return [r for r in rows if r['query'] and r['passage']]


def passage_table(rows):
    """Unique passages (by normalized text) and, per row, the index of its positive."""
    index, passages, groups, positive = {}, [], [], []
    for row in rows:
        key = squash(row['passage'])
        if key not in index:
            index[key] = len(passages)
            passages.append(row['passage'])
            groups.append(set())
        groups[index[key]].add(row['group'])
        positive.append(index[key])
    return passages, groups, positive


def top_ranks(query_vectors, passage_vectors, depth, block=1024):
    """Indices of the `depth` most similar passages per query (torch on GPU when available)."""
    import numpy as np
    import torch
    device = 'cuda' if torch.cuda.is_available() else 'cpu'
    passages = torch.from_numpy(np.asarray(passage_vectors, dtype='float32')).to(device)
    depth = min(depth, len(passage_vectors))
    output = []
    for start in range(0, len(query_vectors), block):
        queries = torch.from_numpy(np.asarray(query_vectors[start:start + block], dtype='float32')).to(device)
        output.append(torch.topk(queries @ passages.T, depth, dim=1).indices.cpu().numpy())
    return np.concatenate(output) if output else np.zeros((0, depth), dtype='int64')


def mine_negatives(rows, positive, groups, ranked, *, skip, count, seed):
    """Sample `count` negatives from ranks [skip, len(ranked)) that share no article/page with the query."""
    rng, result = random.Random(seed), []
    for row, gold, order in zip(rows, positive, ranked):
        pool = [int(i) for i in order[skip:] if int(i) != gold and row['group'] not in groups[int(i)]]
        result.append(rng.sample(pool, min(count, len(pool))))
    return result


def build(name, encode, *, max_train, max_test, negatives, skip, depth, candidates, seed):
    """Returns (train_rows, benchmark, candidate_rows)."""
    rng = random.Random(seed)
    train = load_rows(name, 'train')
    rng.shuffle(train)
    train = train[:max_train] if max_train else train
    passages, groups, positive = passage_table(train)
    ranked = top_ranks(encode([r['query'] for r in train]), encode(passages), depth)
    mined = mine_negatives(train, positive, groups, ranked, skip=skip, count=negatives, seed=seed)
    train_rows = [{'id': f'{name}-{n}', 'query': r['query'], 'positives': [passages[p]], 'negatives': [passages[i] for i in m]}
                  for n, (r, p, m) in enumerate(zip(train, positive, mined)) if m]

    test = load_rows(name, 'test')
    rng.shuffle(test)
    test = test[:max_test] if max_test else test
    passages, groups, positive = passage_table(test)
    ranked = top_ranks(encode([r['query'] for r in test]), encode(passages), candidates)
    queries, candidate_rows = [], []
    for n, (row, gold, order) in enumerate(zip(test, positive, ranked)):
        hits = [int(i) for i in order]
        if gold not in hits:
            hits[-1] = gold  # rerankers are compared on ordering; the gold passage must be a candidate
        # One labelled answer; other passages from the same article/page are unlabelled, not negatives.
        judged = [i for i in hits if i == gold or row['group'] not in groups[i]]
        queries.append({'id': n + 1, 'query': row['query'], 'split': 'dev', 'relevant_docs': [gold],
                        'relevant_chunks': [{'doc_id': gold, 'chunk_text': passages[gold]}],
                        'judged_docs': judged, 'gold_languages': ['vi'], 'intent': [name], 'tags': [f'source:{name}']})
        candidate_rows.append({'id': n + 1, 'query': row['query'],
                               'hits': [{'chunk_id': str(i), 'doc_id': i, 'text': passages[i], 'retrieval_text': passages[i]} for i in hits]})
    benchmark = {'schema': f'hf-{name}-test', 'human_reviewed': True, 'queries': queries,
                 'label_source': {'dataset': DATASETS[name]['path'], 'candidates': f'BGE-M3 top {candidates} over the test passages'}}
    return train_rows, benchmark, candidate_rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=Path('runs/hf'))
    parser.add_argument('--datasets', nargs='+', choices=sorted(DATASETS), default=sorted(DATASETS))
    parser.add_argument('--max-train', type=int, default=15000, help='Questions per dataset (0 = all)')
    parser.add_argument('--max-test', type=int, default=1000, help='Test questions per dataset (0 = all)')
    parser.add_argument('--negatives', type=int, default=7)
    parser.add_argument('--skip', type=int, default=5, help='Ignore the top ranks when mining (likely unlabelled positives)')
    parser.add_argument('--depth', type=int, default=60)
    parser.add_argument('--candidates', type=int, default=20)
    parser.add_argument('--model-cache', type=Path)
    parser.add_argument('--seed', type=int, default=270126)
    args = parser.parse_args(argv)
    from .text_encoder import Encoder
    encode = Encoder(cache_dir=args.model_cache).encode
    args.out.mkdir(parents=True, exist_ok=True)
    summary = {}
    for name in args.datasets:
        train_rows, benchmark, candidate_rows = build(name, encode, max_train=args.max_train, max_test=args.max_test,
                                                      negatives=args.negatives, skip=args.skip, depth=args.depth,
                                                      candidates=args.candidates, seed=args.seed)
        require(train_rows and candidate_rows, f'{name}: no rows built')
        for path, rows in ((args.out / f'train_rows_{name}.jsonl', train_rows), (args.out / f'candidates_{name}_test.jsonl', candidate_rows)):
            path.unlink(missing_ok=True)
            append_jsonl(path, rows)
        write_json(args.out / f'benchmark_{name}_test.json', benchmark)
        summary[name] = {'train_queries': len(train_rows), 'negatives_per_query': sum(len(r['negatives']) for r in train_rows) / len(train_rows),
                         'test_queries': len(candidate_rows),
                         'unlabelled_candidates_per_test_query': sum(args.candidates - len(q['judged_docs']) for q in benchmark['queries']) / len(candidate_rows)}
    write_json(args.out / 'HF_DATA.json', {'settings': {k: str(v) for k, v in vars(args).items()}, 'summary': summary})
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
