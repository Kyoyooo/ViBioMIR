import unittest

from vibiomir.devset import compile_benchmark
from vibiomir.reranker_lora import compare, labelled_pools, ranked_predictions, training_groups, training_rows


def chunk(chunk_id, doc_id):
    return {'chunk_id': chunk_id, 'doc_id': doc_id, 'text': f'văn bản số {chunk_id} về bệnh', 'score': 0.5}


def lookup(chunk_id):
    return {'retrieval_text': f'Tiêu đề\nvăn bản số {chunk_id} về bệnh'}


def fixture(count=30):
    """count questions whose seed doc lands in each split; pool = seed (2), x (0), y (1), z (0)."""
    questions, pools, judgments = [], [], []
    for n in range(count):
        seed, doc = f's{n}', 1000 + n
        questions.append({'seed_id': seed, 'doc_id': doc, 'language': 'vi', 'intent': 'treatment', 'question': f'câu hỏi {n}?', 'status': 'ok'})
        pool = [chunk(seed, doc), chunk(f'x{n}', 5000 + n), chunk(f'y{n}', 6000 + n), chunk(f'z{n}', 7000 + n)]
        pools.append({'seed_id': seed, 'pool': pool})
        judgments += [{'seed_id': seed, 'chunk_id': c['chunk_id'], 'label': label} for c, label in zip(pool, (2, 0, 1, 0))]
    return compile_benchmark(questions, pools, judgments), pools, judgments


class RerankerLoraTest(unittest.TestCase):
    def test_training_rows_use_judged_labels_and_retrieval_text(self):
        benchmark, pools, judgments = fixture()
        rows = training_rows(benchmark, pools, judgments, lookup)
        train_ids = {q['id'] for q in benchmark['queries'] if q['split'] == 'train'}
        self.assertEqual({r['id'] for r in rows}, train_ids)
        row = rows[0]
        self.assertEqual(len(row['positives']), 1)
        self.assertEqual(len(row['negatives']), 2, 'label 1 is left out')
        self.assertTrue(row['positives'][0].startswith('Tiêu đề\n'))

    def test_groups_put_the_positive_first_and_fill_from_negatives(self):
        rows = [{'id': 1, 'query': 'q', 'positives': ['p1', 'p2'], 'negatives': ['n1', 'n2']},
                {'id': 2, 'query': 'q2', 'positives': ['p3'], 'negatives': []}]
        groups = training_groups(rows, 4, seed=1)
        self.assertEqual(len(groups), 2, 'one group per positive; no negatives -> skipped')
        self.assertEqual([g['passages'][0] for g in groups], ['p1', 'p2'])
        self.assertTrue(all(len(g['passages']) == 4 and set(g['passages'][1:]) <= {'n1', 'n2'} for g in groups))
        self.assertEqual(training_groups(rows, 4, seed=1), groups, 'deterministic')

    def test_compare_prefers_the_run_that_ranks_gold_first(self):
        benchmark, pools, judgments = fixture(60)
        candidates = {q['id']: [{'chunk_id': c['chunk_id'], 'doc_id': c['doc_id'], 'text': c['text']} for c, _ in pool][::-1]
                      for q, pool in labelled_pools(benchmark, pools, judgments, 'dev')}
        self.assertGreater(len(candidates), 5)
        gold_first = {qid: [float(h['chunk_id'].startswith('s')) for h in hits] for qid, hits in candidates.items()}
        gold_last = {qid: [-v for v in values] for qid, values in gold_first.items()}
        predictions = ranked_predictions(candidates, gold_first, 1)
        self.assertTrue(all(p['relevant_chunks'][0]['chunk_text'].startswith('văn bản số s') for p in predictions))
        report = compare(benchmark, candidates, {'dense_order': None, 'base': gold_last, 'lora': gold_first}, 'dev', 1)
        self.assertEqual(report['baseline'], 'base')
        self.assertEqual(report['runs']['lora']['chunk']['f2'], 1.0)
        self.assertEqual(report['runs']['base']['chunk']['f2'], 0.0)
        self.assertTrue(report['decision']['lora']['adopt'])
        self.assertFalse(report['decision']['dense_order']['adopt'], 'reversed pool puts gold last, same as base')


if __name__ == '__main__':
    unittest.main()
