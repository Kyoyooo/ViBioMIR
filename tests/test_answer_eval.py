import unittest

from vibiomir.answer_eval import build_report, check_verdict, claim_tasks, claim_text, question_report, ragas_rows
from vibiomir.rag import check_citations


def ev(doc_id, text):
    return {'chunk_id': f'c{doc_id}', 'doc_id': doc_id, 'text': text, 'score': 1.0}


QUERY = {'id': 1, 'query': 'q?', 'split': 'dev', 'relevant_chunks': [{'doc_id': 1, 'chunk_text': 'vàng  một'}],
         'gold_languages': ['vi'], 'intent': ['treatment']}


def record(answer, retrieved, shown):
    return {'id': 1, 'question': 'q?', 'answer': answer, 'retrieved': retrieved, 'evidence': shown,
            'latency_seconds': 1.0, 'usage': {'total_tokens': 10}, **check_citations(answer, len(shown))}


class AnswerEvalTest(unittest.TestCase):
    def test_layers_follow_the_pipeline_order(self):
        gold, other = ev(1, 'vàng một'), ev(2, 'khác')
        cases = [
            (record('Ý [1].', [other], [other]), {0: 'supported'}, 2, 'retrieval_miss'),
            (record('Không đủ thông tin trong tài liệu được cung cấp.', [other], [other]), {}, None, 'correct_abstain'),
            (record('Ý [1].', [other, gold], [other]), {0: 'supported'}, 2, 'context_budget'),
            (record('Không đủ thông tin trong tài liệu được cung cấp.', [gold], [gold]), {}, None, 'wrong_abstain'),
            (record('Ý [1]. Thêm ý không nguồn.', [gold], [gold]), {0: 'supported'}, 2, 'unfaithful'),
            (record('Ý [1].', [gold], [gold]), {0: 'unsupported'}, 2, 'unfaithful'),
            (record('Ý [1].', [gold], [gold]), {0: 'supported'}, 0, 'off_topic'),
            (record('Ý [1]. Ý hai [1].', [gold], [gold]), {0: 'supported', 1: 'partial'}, 2, 'ok'),
        ]
        for rec, verdicts, relevance, layer in cases:
            self.assertEqual(question_report(QUERY, rec, verdicts, relevance)['layer'], layer, rec['answer'])

    def test_faithfulness_counts_uncited_and_reports_unjudged(self):
        gold = ev(1, 'vàng một')
        row = question_report(QUERY, record('A [1]. B [1]. C.', [gold], [gold]), {0: 'supported'}, 2)
        self.assertEqual((row['claims'], row['faithfulness'], row['unsupported_claims'], row['unjudged_claims']), (3, 1 / 3, 1, 1))
        self.assertEqual(row['context_precision'], 1.0)

    def test_only_cited_sentences_reach_the_judge(self):
        rec = record('Có nguồn [1]. Không nguồn.', [ev(1, 'x')], [ev(1, 'x')])
        self.assertEqual([(t[0], t[1]) for t in claim_tasks(rec)], [(1, 0)])
        self.assertEqual(claim_text(rec['sentences'][0]), 'Có nguồn .')
        self.assertEqual(claim_tasks(record('Không đủ thông tin trong tài liệu được cung cấp.', [], [ev(1, 'x')])), [])
        with self.assertRaises(ValueError):
            check_verdict({'verdict': 'yes'})

    def test_report_slices_and_ragas_export(self):
        gold = ev(1, 'vàng một')
        rec = record('Ý [1].', [gold], [gold])
        benchmark = {'queries': [QUERY, {**QUERY, 'id': 2, 'split': 'train'}]}
        report = build_report(benchmark, [rec], [{'id': 1, 'sentence': 0, 'verdict': 'supported'}], [{'id': 1, 'label': 2}], 'dev')
        overall = report['overall']
        self.assertEqual((overall['questions'], overall['faithfulness'], overall['hallucination_rate'], overall['answer_relevance']),
                         (1, 1.0, 0.0, 1.0))
        self.assertEqual(overall['layers']['ok'], 1)
        self.assertEqual(set(report['slices']['gold_languages']), {'vi'})
        self.assertEqual(ragas_rows(benchmark, [rec]), [{'question': 'q?', 'answer': 'Ý [1].', 'contexts': ['vàng một'],
                                                         'ground_truths': ['vàng  một']}])


if __name__ == '__main__':
    unittest.main()
