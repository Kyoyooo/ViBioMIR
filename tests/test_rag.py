from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest

from vibiomir.io import write_json
from vibiomir.rag import ABSTAIN, answer, build_messages, chat, check_citations, from_s09_review
from vibiomir.retrieval_contracts import signed

EVIDENCE = [{'chunk_id': f'c{i}', 'doc_id': 100 + i, 'text': f'Đoạn bằng chứng số {i}.', 'score': 1.0 / i} for i in range(1, 4)]


class RagTest(unittest.TestCase):
    def test_messages_keep_whole_items_within_budget_and_at_least_one(self):
        messages, shown = build_messages('Sỏi thận là gì?', EVIDENCE, max_chars=60)
        self.assertEqual(shown, 1)
        self.assertIn('[1] (doc 101)\nĐoạn bằng chứng số 1.', messages[1]['content'])
        self.assertNotIn('[2]', messages[1]['content'])
        _, shown = build_messages('Sỏi thận là gì?', EVIDENCE, max_chars=10)
        self.assertEqual(shown, 1)

    def test_citations_flag_invalid_and_uncited_sentences(self):
        check = check_citations('Câu một [1]. Câu hai [2, 3]!\nCâu ba không trích dẫn. Câu bốn [7].', 3)
        self.assertEqual([s['citations'] for s in check['sentences']], [[1], [2, 3], [], []])
        self.assertEqual(check['invalid_citations'], [7])
        self.assertEqual(check['uncited_sentences'], [2, 3])
        self.assertFalse(check['abstained'])

    def test_abstention_is_not_an_uncited_sentence(self):
        check = check_citations(ABSTAIN, 3)
        self.assertTrue(check['abstained'])
        self.assertEqual(check['uncited_sentences'], [])

    def test_answer_maps_citations_back_to_chunks(self):
        result = answer('Câu hỏi?', EVIDENCE, lambda messages: ('Trả lời [3]. Thêm ý [1].', {'total_tokens': 9}))
        self.assertEqual(result['cited_evidence'], [{'number': 1, 'chunk_id': 'c1', 'doc_id': 101},
                                                    {'number': 3, 'chunk_id': 'c3', 'doc_id': 103}])
        self.assertEqual(result['usage'], {'total_tokens': 9})

    def test_s09_review_is_signature_checked(self):
        chunk = {'chunk_id': 'x', 'doc_id': 5, 'chunk_text': 'Văn bản gốc', 'selection_score': 2.5}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'query-7.json'
            write_json(path, signed({'id': 7, 'query': 'Hỏi?', 'selected_chunks': [chunk]}))
            self.assertEqual(from_s09_review(path), (7, 'Hỏi?', [{'chunk_id': 'x', 'doc_id': 5, 'text': 'Văn bản gốc', 'score': 2.5}]))
            value = json.loads(path.read_text())
            value['query'] = 'Đã sửa?'
            path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                from_s09_review(path)

    def test_chat_posts_openai_compatible_request(self):
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen['path'] = self.path
                seen['body'] = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                payload = json.dumps({'choices': [{'message': {'content': 'OK [1].'}}], 'usage': {'total_tokens': 3}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            text, usage = chat(f'http://127.0.0.1:{server.server_port}/v1/', 'm', [{'role': 'user', 'content': 'x'}])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual((text, usage), ('OK [1].', {'total_tokens': 3}))
        self.assertEqual(seen['path'], '/v1/chat/completions')
        self.assertEqual((seen['body']['model'], seen['body']['temperature']), ('m', 0))


if __name__ == '__main__':
    unittest.main()
