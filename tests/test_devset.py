from collections import Counter
from pathlib import Path
import tempfile
import unittest

from vibiomir.devset import (agreement, check_generation, check_judgment, cohen_kappa, compile_benchmark, parse_json,
                             read_jsonl, review_sample, run_concurrent, sample_seeds, split_of)
from vibiomir.retrieval_evaluation import score
from vibiomir.review_common import write_csv

SEED = {'seed_id': 's1', 'doc_id': 11, 'text': 'Sỏi thận gây tắc nghẽn\ncần được  điều trị sớm để tránh ứ nước thận.'}


def chunk(chunk_id, doc_id):
    return {'chunk_id': chunk_id, 'doc_id': doc_id, 'text': f'văn bản {chunk_id}', 'score': 0.5}


class FakeStore:
    languages = ['vi_diacritics', 'cjk_likely_zh', 'vi_diacritics', 'mixed_script', 'cjk_likely_zh'] * 40

    def row(self, row_id):
        return self.languages[row_id], {}

    def chunk(self, row_id):
        return {'chunk_id': f'c{row_id}', 'doc_id': row_id, 'chunk_text': f't{row_id}', 'token_count': 50 if row_id % 7 == 0 else 200}


class DevsetTest(unittest.TestCase):
    def test_generation_requires_a_verbatim_quote(self):
        good = check_generation(SEED, {'usable': True, 'question': 'Sỏi thận tắc nghẽn có cần chữa sớm không?',
                                       'intent': 'treatment', 'answer_quote': 'cần được điều trị sớm'})
        self.assertEqual((good['status'], good['intent']), ('ok', 'treatment'))
        self.assertEqual(check_generation(SEED, {'usable': True, 'question': 'Câu hỏi đủ dài?', 'intent': 'x',
                                                 'answer_quote': 'uống nhiều nước'})['status'], 'quote_not_in_passage')
        self.assertEqual(check_generation(SEED, {'usable': False})['status'], 'unusable')
        self.assertEqual(check_generation(SEED, {'usable': True, 'question': 'Ngắn', 'answer_quote': 'Sỏi'})['status'], 'bad_question')
        other = check_generation(SEED, {'usable': True, 'question': 'Sỏi thận là gì vậy ạ?', 'intent': 'bogus', 'answer_quote': 'Sỏi thận'})
        self.assertEqual(other['intent'], 'other')

    def test_json_and_label_parsing(self):
        self.assertEqual(parse_json('Kết quả:\n{"label": 2, "reason": "đúng"}\n'), {'label': 2, 'reason': 'đúng'})
        self.assertEqual(check_judgment({'label': 1})['label'], 1)
        for bad in ({'label': 3}, {'label': '2'}, {'label': True}):
            with self.assertRaises(ValueError):
                check_judgment(bad)

    def test_compile_keeps_confirmed_seeds_and_scores_end_to_end(self):
        questions = [{'seed_id': s, 'doc_id': d, 'language': 'vi', 'intent': 'treatment', 'question': f'q {s}?', 'status': 'ok'}
                     for s, d in (('s1', 11), ('s2', 22), ('s3', 33))] + [{'seed_id': 's4', 'status': 'unusable'}]
        pools = [{'seed_id': 's1', 'pool': [chunk('s1', 11), chunk('x', 44), chunk('y', 55)]},
                 {'seed_id': 's2', 'pool': [chunk('s2', 22)]},
                 {'seed_id': 's3', 'pool': [chunk('s3', 33), chunk('z', 66)]}]
        judgments = [{'seed_id': 's1', 'chunk_id': 's1', 'label': 2}, {'seed_id': 's1', 'chunk_id': 'x', 'label': 2},
                     {'seed_id': 's1', 'chunk_id': 'y', 'label': 1}, {'seed_id': 's2', 'chunk_id': 's2', 'label': 1},
                     {'seed_id': 's3', 'chunk_id': 's3', 'label': 2}]
        benchmark = compile_benchmark(questions, pools, judgments)
        self.assertEqual(benchmark['dropped'], {'seed_not_confirmed': 1, 'not_fully_judged': 1})
        self.assertFalse(benchmark['human_reviewed'])
        [query] = benchmark['queries']
        self.assertEqual((query['relevant_docs'], query['judged_docs']), ([11, 44], [11, 44, 55]))
        self.assertEqual([c['chunk_text'] for c in query['relevant_chunks']], ['văn bản s1', 'văn bản x'])
        perfect = [{'id': 1, 'relevant_docs': [11, 44], 'relevant_chunks': query['relevant_chunks']}]
        report = score(benchmark, perfect, split=query['split'], allow_unjudged_holdout=True)
        self.assertEqual((report['macro']['document']['f2'], report['macro']['chunk']['f2']), (1.0, 1.0))

    def test_split_is_deterministic_and_covers_all_names(self):
        self.assertEqual(split_of(123), split_of(123))
        counts = Counter(split_of(d) for d in range(2000))
        self.assertEqual(set(counts), {'train', 'dev', 'holdout'})
        self.assertGreater(counts['train'], counts['dev'])

    def test_sampler_meets_language_quotas_and_token_filter(self):
        seeds = sample_seeds(FakeStore(), 200, 10, 1)
        self.assertEqual(Counter(s['language'] for s in seeds), {'vi': 6, 'zh': 3, 'mixed': 1})
        self.assertTrue(all(s['token_count'] == 200 for s in seeds))
        self.assertEqual(len({s['seed_id'] for s in seeds}), 10)
        self.assertEqual(seeds, sample_seeds(FakeStore(), 200, 10, 1))

    def test_kappa_and_blind_review_agreement(self):
        self.assertAlmostEqual(cohen_kappa([1, 1, 0, 0], [1, 0, 0, 0]), 0.5)
        self.assertEqual(cohen_kappa([2, 2], [2, 2]), 1.0)
        questions = [{'seed_id': 's1', 'doc_id': d, 'question': 'q?', 'status': 'ok'} for d in range(200)
                     if split_of(d) == 'dev'][:1]
        pools = [{'seed_id': 's1', 'pool': [chunk(f'c{i}', i) for i in range(6)]}]
        judgments = [{'seed_id': 's1', 'chunk_id': f'c{i}', 'label': i % 3} for i in range(6)]
        rows, key = review_sample(questions, pools, judgments, 6, 0)
        self.assertEqual(len(rows), 6)
        self.assertNotIn('judge_label', rows[0])
        for row in rows:
            row['human_label'] = str(key[row['pair_id']])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'review.csv'
            write_csv(path, list(rows[0]), rows)
            report = agreement(path, key)
        self.assertEqual((report['pairs'], report['exact_agreement'], report['kappa_3_class']), (6, 1.0, 1.0))

    def test_failed_tasks_are_skipped_and_others_saved(self):
        def work(n):
            if n == 2:
                raise ValueError('bad output')
            return {'n': n}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'out.jsonl'
            failed = run_concurrent([1, 2, 3], work, output, 2)
            self.assertEqual(sorted(r['n'] for r in read_jsonl(output)), [1, 3])
        self.assertEqual(failed, {'ValueError': 1})


if __name__ == '__main__':
    unittest.main()
