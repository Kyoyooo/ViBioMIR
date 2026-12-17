import unittest
from unittest import mock

import numpy as np

from vibiomir import hf_rerank
from vibiomir.reranker_lora import compare


def unit(*values):
    vector = np.zeros(4, dtype='float32')
    vector[:len(values)] = values
    return vector / np.linalg.norm(vector)


def fake_rows(name, split):
    rows = []
    for article in range(6):
        for paragraph in range(3):
            rows.append({'query': f'{split} câu hỏi {article}-{paragraph}', 'passage': f'bài {article} đoạn {paragraph}', 'group': f'url{article}'})
    rows.append({'query': f'{split} hỏi lại', 'passage': 'bài 0  đoạn 0', 'group': 'url0'})  # same passage after squash
    return rows


def fake_encode(texts):
    """Queries and passages of the same article point the same way."""
    output = []
    for text in texts:
        article = int(text.split()[-1].split('-')[0]) if 'câu hỏi' in text else (0 if 'hỏi lại' in text else int(text.split()[1]))
        output.append(unit(*([0.0] * article + [1.0])) if article < 4 else unit(0, 0, 0, 1) * (1 + article))
    return np.stack(output)


class HuggingFaceDataTest(unittest.TestCase):
    def test_passage_table_dedupes_and_tracks_groups(self):
        passages, groups, positive = hf_rerank.passage_table(fake_rows('x', 'train'))
        self.assertEqual(len(passages), 18)
        self.assertEqual(positive[-1], positive[0])

    def test_mined_negatives_skip_top_ranks_and_same_article(self):
        rows = fake_rows('x', 'train')
        passages, groups, positive = hf_rerank.passage_table(rows)
        ranked = hf_rerank.top_ranks(fake_encode([r['query'] for r in rows]), fake_encode(passages), 18)
        mined = hf_rerank.mine_negatives(rows, positive, groups, ranked, skip=2, count=5, seed=1)
        for row, gold, negatives, order in zip(rows, positive, mined, ranked):
            self.assertNotIn(gold, negatives)
            self.assertTrue(all(row['group'] not in groups[i] for i in negatives))
            self.assertTrue(set(negatives).isdisjoint(int(i) for i in order[:2]))
            self.assertEqual(len(negatives), 5)

    def test_build_outputs_score_with_the_shared_scorer(self):
        with mock.patch.object(hf_rerank, 'load_rows', fake_rows):
            train, benchmark, candidates = hf_rerank.build('vimedaqa', fake_encode, max_train=0, max_test=0, negatives=3,
                                                           skip=1, depth=18, candidates=5, seed=1)
        self.assertEqual(len(train), 19)
        self.assertTrue(all(len(r['positives']) == 1 and r['negatives'] for r in train))
        for query, row in zip(benchmark['queries'], candidates):
            hits = [h['doc_id'] for h in row['hits']]
            self.assertIn(query['relevant_docs'][0], hits)
            self.assertTrue(set(query['judged_docs']) <= set(hits))
        gold_first = {row['id']: [float(h['doc_id'] == q['relevant_docs'][0]) for h in row['hits']]
                      for row, q in zip(candidates, benchmark['queries'])}
        report = compare(benchmark, {r['id']: r['hits'] for r in candidates}, {'base': None, 'lora': gold_first}, 'dev', 1)
        self.assertEqual(report['runs']['lora']['chunk']['f2'], 1.0)


if __name__ == '__main__':
    unittest.main()
