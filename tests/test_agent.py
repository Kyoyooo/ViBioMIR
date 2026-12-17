import asyncio
import importlib.util
import json
import re
import unittest

from vibiomir.agent import build_graph, make_nodes, retry_reasons, run_agent
from vibiomir.query_understanding import EMPTY, check_analysis, constraint_note, fuse

QUESTION = 'Bé 2 tháng không bị sốt nhưng ho nhiều. Ho có nguy hiểm không và nên dùng thuốc gì?'


def hit(chunk_id, doc_id=None):
    return {'chunk_id': chunk_id, 'doc_id': doc_id or sum(map(ord, chunk_id)), 'text': f'đoạn {chunk_id}', 'score': 1.0}


class FakeLLM:
    """Analysis finds two facets; the first answer cites only [1], the second also the facet-2 passage."""

    def __init__(self):
        self.answers = 0

    def __call__(self, messages):
        user = messages[-1]['content']
        if 'Phân tích câu hỏi' in user:
            return json.dumps({'main_topic': 'ho nhiều', 'facets': [{'text': 'Ho có nguy hiểm không', 'aspect': 'mức độ'},
                                                                   {'text': 'nên dùng thuốc gì', 'aspect': 'điều trị'}],
                               'constraints': {'population': ['Bé 2 tháng'], 'negation': ['không bị sốt']}}), {}
        self.answers += 1
        if self.answers == 1:
            return 'Ho ở trẻ nhỏ cần theo dõi [1].', {}
        number = int(re.search(r'\[(\d+)\] \(doc \d+\)\nđoạn drug1', user).group(1))
        return f'Ho ở trẻ nhỏ cần theo dõi [1]. Thuốc phải theo chỉ định [{number}].', {}


def fake_search(text, top_k):
    pools = {QUESTION: ['orig1', 'orig2', 'orig3'], 'Ho có nguy hiểm không': ['orig1', 'risk1', 'risk2'],
             'nên dùng thuốc gì': [f'filler{i}' for i in range(3)] + ['drug1']}
    return [hit(c) for c in pools[text][:top_k]]


class QueryUnderstandingTest(unittest.TestCase):
    def test_only_exact_slices_survive(self):
        output = {'main_topic': 'viêm phổi', 'facets': [{'text': 'Ho có nguy hiểm không'}, {'text': 'Ho có nguy hiểm không'},
                                                       {'text': QUESTION}, {'text': 'thuốc kháng sinh'}],
                  'constraints': {'population': ['Bé 2 tháng', 'trẻ sơ sinh'], 'negation': ['không bị sốt'], 'time': 'hôm qua'}}
        analysis = check_analysis(QUESTION, output)
        self.assertEqual([(f['id'], f['text']) for f in analysis['facets']], [('facet_1', 'Ho có nguy hiểm không')])
        facet = analysis['facets'][0]
        self.assertEqual(QUESTION[facet['start']:facet['end']], facet['text'])
        self.assertIsNone(analysis['main_topic'])
        self.assertEqual(analysis['constraints']['population'], ['Bé 2 tháng'])
        self.assertEqual(analysis['constraints']['time'], [])
        self.assertEqual(analysis['dropped'], 2 + 1 + 1 + 1)  # duplicate and whole-question facets, population, time, topic
        note = constraint_note(analysis)
        self.assertIn('đối tượng: Bé 2 tháng', note)
        self.assertIn('phủ định: không bị sốt', note)
        self.assertIsNone(constraint_note(EMPTY))

    def test_rrf_keeps_branch_provenance(self):
        fused = fuse([('original', [hit('a'), hit('b')]), ('facet_1', [hit('b'), hit('c')])])
        self.assertEqual([h['chunk_id'] for h in fused], ['b', 'a', 'c'])
        self.assertEqual(fused[0]['branches'], ['original', 'facet_1'])


class AgentTest(unittest.TestCase):
    def run_nodes(self, llm):
        nodes, state = make_nodes(llm, fake_search, top_k=3, pool_step=3), {'question': QUESTION}
        for name in ('analyze', 'retrieve', 'generate'):
            state.update(nodes[name](state))
        while nodes['route'](state) == 'retrieve':
            for name in ('retrieve', 'generate'):
                state.update(nodes[name](state))
        return state

    def test_uncovered_facet_triggers_one_deeper_retrieval(self):
        state = self.run_nodes(FakeLLM())
        self.assertEqual(state['attempts'], 2)
        self.assertEqual([t['node'] for t in state['trace']], ['analyze', 'retrieve', 'generate', 'retrieve', 'generate'])
        self.assertEqual(state['trace'][2]['retry_reasons'], ['uncovered_facets'])
        self.assertEqual(state['trace'][4]['retry_reasons'], [])
        self.assertEqual(state['retrieved'][0]['chunk_id'], 'orig1', 'cited evidence stays first')
        self.assertEqual({c['chunk_id'] for c in state['result']['cited_evidence']}, {'orig1', 'drug1'})

    def test_analysis_failure_falls_back_to_original_query(self):
        llm = lambda messages: ('không phải JSON', {}) if 'Phân tích' in messages[-1]['content'] else ('Trả lời [1].', {})
        state = self.run_nodes(llm)
        self.assertEqual(state['analysis']['facets'], [])
        self.assertEqual(state['analysis']['error'], 'ValueError')
        self.assertEqual(state['attempts'], 1)
        self.assertEqual(retry_reasons(state), [])

    def test_attempts_are_capped(self):
        state = self.run_nodes(lambda messages: ('Không đủ thông tin trong tài liệu được cung cấp.', {}))
        self.assertEqual(state['attempts'], 2)
        self.assertEqual(retry_reasons(state), ['abstained'])

    @unittest.skipUnless(importlib.util.find_spec('langgraph'), 'langgraph not installed')
    def test_langgraph_matches_the_plain_node_loop(self):
        result = run_agent(build_graph(FakeLLM(), fake_search, top_k=3, pool_step=3), QUESTION)
        self.assertEqual(result['attempts'], 2)
        self.assertEqual({c['chunk_id'] for c in result['cited_evidence']}, {'orig1', 'drug1'})
        self.assertIn('retrieved', result)


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'mcp not installed')
class McpTest(unittest.TestCase):
    def test_tools_are_registered(self):
        from vibiomir.mcp_server import server
        names = {tool.name for tool in asyncio.run(server.list_tools())}
        self.assertEqual(names, {'search_medical_documents', 'analyze_medical_question', 'answer_medical_question'})


if __name__ == '__main__':
    unittest.main()
