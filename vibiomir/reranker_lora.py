"""LoRA fine-tuning of the pinned BGE reranker on the silver dev set's train split,
and a paired comparison with the base reranker on the dev split.

export (local CPU) writes small JSONL files with the reranker's own input text
(retrieval_text: title + heading + chunk), so train and evaluate need no artifacts
and run on a Colab GPU. Positives are chunks the judge labelled 2; hard negatives
are chunks from the same retrieval pool labelled 0. Label-1 chunks are left out.
"""
import argparse
import hashlib
import json
from pathlib import Path
import random
import sqlite3
import time

from .devset import append_jsonl, read_jsonl
from .chunk_batches import read_json
from .io import write_json
from .retrieval_contracts import require
from .retrieval_evaluation import paired_bootstrap, score

POLICY_FILE = Path(__file__).resolve().parents[1] / 'configs/retrieval_stage9.json'


def candidate(chunk, score_value):
    return {'chunk_id': chunk['chunk_id'], 'doc_id': chunk['doc_id'], 'text': chunk['chunk_text'],
            'retrieval_text': chunk['retrieval_text'], 'score': score_value}


def labelled_pools(benchmark, pools, judgments, split):
    """(query, [(chunk, label)]) for every benchmark question in the split."""
    labels = {(j['seed_id'], j['chunk_id']): j['label'] for j in judgments}
    pools = {p['seed_id']: p['pool'] for p in pools}
    for query in benchmark['queries']:
        if query['split'] == split:
            seed = query['seed_chunk_id']
            yield query, [(chunk, labels[(seed, chunk['chunk_id'])]) for chunk in pools[seed]]


def training_rows(benchmark, pools, judgments, lookup, split='train'):
    rows = []
    for query, pool in labelled_pools(benchmark, pools, judgments, split):
        positives = [lookup(c['chunk_id'])['retrieval_text'] for c, label in pool if label == 2]
        negatives = [lookup(c['chunk_id'])['retrieval_text'] for c, label in pool if label == 0]
        rows.append({'id': query['id'], 'query': query['query'], 'positives': positives, 'negatives': negatives})
    return rows


def training_groups(rows, group_size, seed):
    """One group per positive: [positive, group_size-1 judged negatives]; queries without negatives are skipped."""
    rng, groups = random.Random(seed), []
    for row in rows:
        if not row['negatives']:
            continue
        count = group_size - 1
        for positive in row['positives']:
            negatives = rng.sample(row['negatives'], count) if len(row['negatives']) >= count else rng.choices(row['negatives'], k=count)
            groups.append({'id': row['id'], 'query': row['query'], 'passages': [positive, *negatives]})
    return groups


def train(groups, policy, output_dir, *, epochs=2, learning_rate=2e-4, rank=16, alpha=32, dropout=0.1, batch_groups=2,
          accumulation=8, max_steps=None, max_length=None, cache_dir=None, seed=270126, log=print):
    """Listwise loss: softmax over each group's logits, target = the positive at index 0."""
    import peft
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer
    require(groups and len({len(g['passages']) for g in groups}) == 1, 'Groups must be non-empty and equal-sized')
    torch.manual_seed(seed)
    device = 'cuda' if torch.cuda.is_available() else 'cpu'
    dtype = (torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16) if device == 'cuda' else None
    tokenizer = AutoTokenizer.from_pretrained(policy['model_id'], revision=policy['revision'], cache_dir=cache_dir, use_fast=True)
    model = AutoModelForSequenceClassification.from_pretrained(policy['model_id'], revision=policy['revision'], cache_dir=cache_dir,
                                                               use_safetensors=True, dtype=torch.float32).to(device)
    require(model.config.num_labels == 1, 'Expected a single-logit reranker head')
    # SEQ_CLS also trains the (small) classification head fully.
    config = peft.LoraConfig(task_type='SEQ_CLS', r=rank, lora_alpha=alpha, lora_dropout=dropout,
                             target_modules=['query', 'key', 'value'])
    model = peft.get_peft_model(model, config)
    if device == 'cuda':
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={'use_reentrant': False})
    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=learning_rate, weight_decay=0.01)
    batches_per_epoch = -(-len(groups) // batch_groups)
    total = max_steps or -(-epochs * batches_per_epoch // accumulation)
    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lambda step: min(1.0, (step + 1) / max(1, total // 10)) * max(0.0, 1 - step / total))
    scaler = torch.amp.GradScaler(enabled=dtype == torch.float16)
    size, rng, history, step, started = len(groups[0]['passages']), random.Random(seed), [], 0, time.perf_counter()
    model.train()
    for epoch in range(epochs):
        order = list(range(len(groups)))
        rng.shuffle(order)
        losses = []
        for batch_index, start in enumerate(range(0, len(order), batch_groups)):
            batch = [groups[i] for i in order[start:start + batch_groups]]
            features = tokenizer([g['query'] for g in batch for _ in g['passages']], [p for g in batch for p in g['passages']],
                                 truncation='longest_first', max_length=max_length or policy['max_pair_tokens'],
                                 padding=True, return_tensors='pt').to(device)
            with torch.autocast(device_type=device, dtype=dtype, enabled=dtype is not None):
                logits = model(**features).logits.float().view(len(batch), size)
            loss = torch.nn.functional.cross_entropy(logits, torch.zeros(len(batch), dtype=torch.long, device=device))
            scaler.scale(loss / accumulation).backward()
            losses.append(loss.item())
            if (batch_index + 1) % accumulation == 0 or start + batch_groups >= len(order):
                scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                scaler.step(optimizer)
                scaler.update()
                optimizer.zero_grad(set_to_none=True)
                scheduler.step()
                step += 1
                log(json.dumps({'epoch': epoch, 'step': step, 'loss': round(sum(losses[-accumulation:]) / len(losses[-accumulation:]), 4)}))
                if step >= total:
                    break
        history.append({'epoch': epoch, 'mean_loss': sum(losses) / len(losses), 'batches': len(losses)})
        if step >= total:
            break
    output_dir = Path(output_dir)
    model.save_pretrained(output_dir)
    manifest = {'base': {k: policy[k] for k in ('model_id', 'revision')}, 'lora': {'rank': rank, 'alpha': alpha, 'dropout': dropout,
                'target_modules': ['query', 'key', 'value'], 'fully_trained': sorted(model.peft_config['default'].modules_to_save or [])},
                'trainable_parameters': trainable,
                'training': {'groups': len(groups), 'queries': len({g['id'] for g in groups}), 'group_size': size, 'epochs': epochs,
                             'learning_rate': learning_rate, 'batch_groups': batch_groups, 'accumulation': accumulation,
                             'optimizer_steps': step, 'max_length': max_length or policy['max_pair_tokens'], 'seed': seed,
                             'device': device, 'dtype': str(dtype), 'seconds': round(time.perf_counter() - started, 1)},
                'history': history, 'versions': {'torch': torch.__version__, 'peft': peft.__version__}}
    write_json(output_dir / 'TRAINING_MANIFEST.json', manifest)
    return manifest


def attach_adapter(reranker, adapter):
    """Merge a LoRA adapter into a stage9/stage10 reranker in place."""
    from peft import PeftModel
    manifest = read_json(Path(adapter) / 'TRAINING_MANIFEST.json')
    require(manifest['base'] == {k: reranker.policy[k] for k in ('model_id', 'revision')}, 'Adapter was trained on another base model')
    reranker.model = PeftModel.from_pretrained(reranker.model, str(adapter)).merge_and_unload().eval()
    reranker.registry = {**reranker.registry, 'lora_adapter': str(adapter)}
    return reranker


def load_reranker(policy, cache_dir, adapter=None):
    import torch
    if torch.cuda.is_available():
        from .stage9_reranker import Reranker
        reranker = Reranker(policy, batch_size=16, padded_tokens=16384)
    else:
        from .stage10_models import CPUReranker
        reranker = CPUReranker(policy, cache_dir)
    return attach_adapter(reranker, adapter) if adapter else reranker


def score_cache():
    # Cache keys do not include the adapter, so every model gets its own cache.
    cache = sqlite3.connect(':memory:')
    cache.execute('CREATE TABLE scores(key TEXT PRIMARY KEY,payload TEXT NOT NULL)')
    return cache


def ranked_predictions(candidates, scores, top_k):
    """candidates: {id: [hit]}, scores: {id: [float]} or None for the candidate order."""
    rows = []
    for query_id, hits in candidates.items():
        order = hits if scores is None else [h for _, h in sorted(zip(scores[query_id], hits), key=lambda x: -x[0])]
        top = order[:top_k]
        rows.append({'id': query_id, 'relevant_docs': list(dict.fromkeys(h['doc_id'] for h in top)),
                     'relevant_chunks': [{'doc_id': h['doc_id'], 'chunk_text': h['text']} for h in top]})
    return rows


def compare(benchmark, candidates, run_scores, split, top_k):
    """Score each run; bootstrap every run against the first reranker run and decide adoption."""
    reports = {name: score(benchmark, ranked_predictions(candidates, scores, top_k), split=split)
               for name, scores in run_scores.items()}
    names = list(run_scores)
    baseline = 'base' if 'base' in reports else names[0]
    summary = {name: {**report['macro'], 'unjudged_documents_retrieved': report['unjudged_documents_retrieved']}
               for name, report in reports.items()}
    tests = {name: paired_bootstrap(reports[baseline], reports[name])['right_minus_left'] for name in names if name != baseline}
    decision = {}
    for name, test in tests.items():
        better = [level for level, value in test.items() if value['bootstrap_95'][0] > 0]
        worse = [level for level, value in test.items() if value['bootstrap_95'][1] < 0]
        decision[name] = {'better': better, 'worse': worse, 'adopt': bool(better) and not worse}
    return {'split': split, 'top_k': top_k, 'queries': len(candidates), 'baseline': baseline, 'runs': summary,
            'bootstrap_vs_baseline': tests, 'decision': decision}


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work-dir', type=Path, default=Path('runs/devset'))
    parser.add_argument('--model-cache', type=Path, default=Path('artifacts/stage10_models'))
    commands = parser.add_subparsers(dest='command', required=True)
    export = commands.add_parser('export', help='Local CPU: training rows and reranking candidates with retrieval_text')
    export.add_argument('--vector-dir', type=Path, default=Path('artifacts/dense_stage8_bge_structure/merged'))
    export.add_argument('--index-dir', type=Path, default=Path('artifacts/dense_stage8_bge_structure/index_ivfpq'))
    export.add_argument('--chunk-dir', type=Path, default=Path('artifacts/chunks_stage5_full_structure'))
    export.add_argument('--depth', type=int, default=50, help='Dense candidates per dev question')
    fit = commands.add_parser('train', help='GPU: LoRA on the train split')
    fit.add_argument('--output', type=Path, default=None, help='Adapter directory (default: <work-dir>/rerank/lora)')
    fit.add_argument('--rows', type=Path, action='append', default=[],
                     help='Repeatable train_rows files (default: <work-dir>/rerank/train_rows.jsonl); e.g. runs/hf/train_rows_vimedaqa.jsonl')
    fit.add_argument('--group-size', type=int, default=8)
    fit.add_argument('--epochs', type=int, default=2)
    fit.add_argument('--learning-rate', type=float, default=2e-4)
    fit.add_argument('--rank', type=int, default=16)
    fit.add_argument('--batch-groups', type=int, default=2)
    fit.add_argument('--accumulation', type=int, default=8)
    fit.add_argument('--max-steps', type=int)
    fit.add_argument('--max-length', type=int)
    fit.add_argument('--seed', type=int, default=270126)
    evaluate = commands.add_parser('evaluate', help='GPU or CPU: dense order vs base vs LoRA on the dev split')
    evaluate.add_argument('--adapter', type=Path, action='append', default=[], help='Repeatable; name=path or path')
    evaluate.add_argument('--candidates', choices=['pool', 'dense'], default='dense',
                          help='pool: the fully judged pool; dense: top --depth dense hits (unjudged hits count as non-relevant)')
    evaluate.add_argument('--top-k', type=int, default=10)
    evaluate.add_argument('--split', choices=['dev', 'holdout'], default='dev')
    evaluate.add_argument('--benchmark', type=Path, help='Default: <work-dir>/benchmark.json')
    evaluate.add_argument('--candidates-file', type=Path, help='Overrides --candidates, e.g. runs/hf/candidates_vimedaqa_test.jsonl')
    args = parser.parse_args(argv)
    work, rerank = args.work_dir, args.work_dir / 'rerank'
    policy = read_json(POLICY_FILE)['reranker']
    benchmark_path = getattr(args, 'benchmark', None) or work / 'benchmark.json'
    benchmark = read_json(benchmark_path) if args.command != 'train' else None

    if args.command == 'export':
        from .rag import ChunkStore, DenseRetriever
        store = ChunkStore(args.vector_dir, args.chunk_dir)
        pools, judgments = read_jsonl(work / 'pools.jsonl'), read_jsonl(work / 'judgments.jsonl')
        rerank.mkdir(parents=True, exist_ok=True)
        rows = training_rows(benchmark, pools, judgments, store.by_id)
        (rerank / 'train_rows.jsonl').unlink(missing_ok=True)
        append_jsonl(rerank / 'train_rows.jsonl', rows)
        retriever, counts = None, {}
        for split in ('dev', 'holdout'):
            pool_rows = [{'id': q['id'], 'query': q['query'], 'hits': [candidate(store.by_id(c['chunk_id']), c.get('score')) for c, _ in pool]}
                         for q, pool in labelled_pools(benchmark, pools, judgments, split)]
            (rerank / f'candidates_{split}_pool.jsonl').unlink(missing_ok=True)
            append_jsonl(rerank / f'candidates_{split}_pool.jsonl', pool_rows)
            dense_path = rerank / f'candidates_{split}_dense.jsonl'
            have = {row['id'] for row in read_jsonl(dense_path)}
            for row in pool_rows:
                if row['id'] not in have:
                    retriever = retriever or DenseRetriever(args.vector_dir, args.index_dir, args.chunk_dir, args.model_cache)
                    vectors, _ = retriever.encoder.encode([row['query']])
                    values, ids = retriever.index.search(vectors, args.depth)
                    hits = [candidate(store.chunk(int(i)), float(s)) for i, s in zip(ids[0], values[0]) if i >= 0]
                    append_jsonl(dense_path, [{'id': row['id'], 'query': row['query'], 'hits': hits}])
            counts[split] = len(pool_rows)
        print(json.dumps({'train_queries': len(rows), 'train_positives': sum(len(r['positives']) for r in rows),
                          'train_negatives': sum(len(r['negatives']) for r in rows),
                          'queries_without_negatives': sum(not r['negatives'] for r in rows), 'candidates': counts}))
    elif args.command == 'train':
        sources = args.rows or [rerank / 'train_rows.jsonl']
        rows = [row for path in sources for row in read_jsonl(path)]
        require(rows, 'No training rows; run export or hf_rerank build first')
        groups = training_groups(rows, args.group_size, args.seed)
        output = args.output or rerank / 'lora'
        manifest = train(groups, policy, output, epochs=args.epochs, learning_rate=args.learning_rate, rank=args.rank,
                         alpha=2 * args.rank, batch_groups=args.batch_groups, accumulation=args.accumulation,
                         max_steps=args.max_steps, max_length=args.max_length, seed=args.seed,
                         cache_dir=args.model_cache if args.model_cache.exists() else None)
        manifest['data'] = {'train_rows': {str(path): {'sha256': sha256(path), 'rows': len(read_jsonl(path))} for path in sources}}
        write_json(output / 'TRAINING_MANIFEST.json', manifest)
        print(json.dumps(manifest['training']))
    else:
        candidates_path = args.candidates_file or rerank / f'candidates_{args.split}_{args.candidates}.jsonl'
        rows = read_jsonl(candidates_path)
        require(rows, f'No candidates in {candidates_path}; run export or hf_rerank build first')
        candidates = {row['id']: row['hits'] for row in rows}
        queries = {row['id']: row['query'] for row in rows}
        runs = {'dense_order': None}
        adapters = [a.split('=', 1) if '=' in str(a) else (Path(a).name, a) for a in map(str, args.adapter)]
        cache_dir = args.model_cache if args.model_cache.exists() else None
        for name, adapter in [('base', None), *adapters]:
            reranker, cache, started = load_reranker(policy, cache_dir, adapter), score_cache(), time.perf_counter()
            runs[name] = {qid: [v['score'] for v in reranker.score(queries[qid], [h['retrieval_text'] for h in hits], cache)]
                          for qid, hits in candidates.items()}
            print(json.dumps({'run': name, 'seconds': round(time.perf_counter() - started, 1)}), flush=True)
            del reranker
        report = compare(benchmark, candidates, runs, args.split, args.top_k)
        report['candidates'] = str(candidates_path)
        report['benchmark'] = str(benchmark_path)
        report['adapters'] = {name: read_json(Path(path) / 'TRAINING_MANIFEST.json') for name, path in adapters}
        name = candidates_path.stem.removeprefix('candidates_') if args.candidates_file else f'{args.split}_{args.candidates}'
        rerank.mkdir(parents=True, exist_ok=True)
        write_json(rerank / f'COMPARE_{name}_top{args.top_k}.json', report)
        print(json.dumps({k: report[k] for k in ('runs', 'decision')}, indent=2))


if __name__ == '__main__':
    main()
