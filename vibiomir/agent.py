"""LangGraph agent: analyze → retrieve (original + facets, RRF) → answer → check, and
retrieve again with a deeper pool when the answer abstains, leaves a sentence uncited,
cites evidence that was not shown, or leaves a facet without cited evidence.

Nodes are plain functions over injected `llm` and `search`, so they are tested
without a model; build_graph() wires them into a LangGraph StateGraph.
"""
import time
from typing import TypedDict

from .query_understanding import EMPTY, analyze_query, constraint_note, fuse
from .rag import answer


class AgentState(TypedDict, total=False):
    question: str
    analysis: dict
    retrieved: list
    result: dict
    attempts: int
    trace: list


def facet_gaps(analysis, retrieved, result):
    """Facets none of whose retrieved hits were cited."""
    cited = {result['evidence'][c['number'] - 1]['chunk_id'] for c in result['cited_evidence']}
    covered = {name for hit in retrieved if hit['chunk_id'] in cited for name in hit.get('branches', [])}
    return [f['id'] for f in analysis['facets'] if f['id'] not in covered]


def retry_reasons(state):
    result = state['result']
    reasons = []
    if result['abstained']:
        reasons.append('abstained')
    if result['uncited_sentences']:
        reasons.append('uncited_sentences')
    if result['invalid_citations']:
        reasons.append('invalid_citations')
    if not result['abstained'] and facet_gaps(state['analysis'], state['retrieved'], result):
        reasons.append('uncovered_facets')
    return reasons


def make_nodes(llm, search, *, analysis_llm=None, top_k=8, pool_step=8, max_attempts=2, max_chars=12000):
    """analysis_llm: the same model in JSON mode, if the endpoint supports it."""
    def analyze(state):
        try:
            analysis = analyze_query(state['question'], analysis_llm or llm)
        except (ValueError, KeyError, TypeError) as exc:  # analysis is optional; fall back to the original query only
            analysis = {**EMPTY, 'error': type(exc).__name__}
        return {'analysis': analysis, 'attempts': 0,
                'trace': [{'node': 'analyze', 'facets': len(analysis['facets']), 'error': analysis.get('error')}]}

    def retrieve(state):
        depth = top_k + pool_step * state['attempts']
        branches = [('original', search(state['question'], depth))]
        branches += [(f['id'], search(f['text'], depth)) for f in state['analysis']['facets']]
        fused = fuse(branches)  # not cut at depth: facet-only hits rank low but must stay reachable
        previous = state.get('result')
        if previous:
            # Keep what the last answer cited, then put evidence it has not seen yet ahead of the rest.
            cited = {c['chunk_id'] for c in previous['cited_evidence']}
            seen = {e['chunk_id'] for e in previous['evidence']}
            fused = sorted(fused, key=lambda h: (h['chunk_id'] not in cited, h['chunk_id'] in seen))
        return {'retrieved': fused,
                'trace': state['trace'] + [{'node': 'retrieve', 'depth': depth, 'branches': len(branches), 'hits': len(fused)}]}

    def generate(state):
        result = answer(state['question'], state['retrieved'], llm, max_chars=max_chars, notes=constraint_note(state['analysis']))
        state = {**state, 'result': result, 'attempts': state['attempts'] + 1}
        return {'result': result, 'attempts': state['attempts'],
                'trace': state['trace'] + [{'node': 'generate', 'attempt': state['attempts'], 'retry_reasons': retry_reasons(state)}]}

    def route(state):
        return 'retrieve' if state['attempts'] < max_attempts and retry_reasons(state) else 'end'

    return {'analyze': analyze, 'retrieve': retrieve, 'generate': generate, 'route': route}


def build_graph(llm, search, **options):
    from langgraph.graph import END, START, StateGraph
    nodes = make_nodes(llm, search, **options)
    graph = StateGraph(AgentState)
    for name in ('analyze', 'retrieve', 'generate'):
        graph.add_node(name, nodes[name])
    graph.add_edge(START, 'analyze')
    graph.add_edge('analyze', 'retrieve')
    graph.add_edge('retrieve', 'generate')
    graph.add_conditional_edges('generate', nodes['route'], {'retrieve': 'retrieve', 'end': END})
    return graph.compile()


def run_agent(graph, question):
    """Same record shape as rag.answer plus retrieved, analysis, attempts and trace."""
    started = time.perf_counter()
    state = graph.invoke({'question': question})
    return {**state['result'], 'latency_seconds': round(time.perf_counter() - started, 3),
            'retrieved': state['retrieved'], 'analysis': state['analysis'], 'attempts': state['attempts'], 'trace': state['trace']}
