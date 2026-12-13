"""MCP server exposing ViBioMIR search, query analysis and the answering agent.

Run over stdio (`python -m vibiomir.mcp_server`) from the repository root, so the
default artifact paths resolve. LLM tools read VIBIOMIR_LLM_URL, VIBIOMIR_LLM_MODEL
and VIBIOMIR_LLM_API_KEY; search works without an LLM. The retriever loads once,
on first use (~10 s on CPU).
"""
from functools import lru_cache, partial
import os
import threading

from mcp.server.fastmcp import FastMCP

from .agent import build_graph, run_agent
from .query_understanding import analyze_query
from .rag import DenseRetriever, chat

server = FastMCP('vibiomir')
_search_lock = threading.Lock()


@lru_cache(maxsize=1)
def retriever():
    root = os.environ.get('VIBIOMIR_ARTIFACTS', 'artifacts')
    return DenseRetriever(f'{root}/dense_stage8_bge_structure/merged', f'{root}/dense_stage8_bge_structure/index_ivfpq',
                          f'{root}/chunks_stage5_full_structure', f'{root}/stage10_models')


def search(text, top_k):
    with _search_lock:  # one CPU encoder and SQLite reader
        return retriever().search(text, top_k=top_k)


def llm():
    url = os.environ.get('VIBIOMIR_LLM_URL')
    if not url:
        raise ValueError('Set VIBIOMIR_LLM_URL to an OpenAI-compatible endpoint (see colab/vllm_server.ipynb)')
    return partial(chat, url, os.environ.get('VIBIOMIR_LLM_MODEL', 'Qwen/Qwen2.5-7B-Instruct-AWQ'),
                   api_key=os.environ.get('VIBIOMIR_LLM_API_KEY', 'EMPTY'))


@server.tool()
def search_medical_documents(query: str, top_k: int = 8) -> list[dict]:
    """Search 5.5M Vietnamese/English/Chinese biomedical passages. Returns original passage text with doc_id, chunk_id and score."""
    return search(query, max(1, min(top_k, 50)))


@server.tool()
def analyze_medical_question(question: str) -> dict:
    """Split a Vietnamese medical question into facets and constraints; every value is an exact quote of the question."""
    return analyze_query(question, partial(llm(), response_format={'type': 'json_object'}))


@server.tool()
def answer_medical_question(question: str) -> dict:
    """Answer in Vietnamese from retrieved evidence only, citing passages; reports uncited sentences and abstentions."""
    model = llm()
    result = run_agent(build_graph(model, search, analysis_llm=partial(model, response_format={'type': 'json_object'})), question)
    return {key: result[key] for key in ('answer', 'abstained', 'uncited_sentences', 'invalid_citations',
                                         'cited_evidence', 'evidence', 'attempts', 'trace')}


if __name__ == '__main__':
    server.run()
