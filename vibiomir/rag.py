"""Grounded Vietnamese answers over retrieved original evidence, with checked citations.

The generator is any OpenAI-compatible chat endpoint (vLLM on Colab, see
colab/vllm_server.ipynb). Evidence text is passed verbatim and never rewritten;
the answer cites evidence by number and every citation is mapped back to
chunk_id/doc_id. Answers are not stored as evidence and are not submissions.
"""
import argparse
from functools import lru_cache
import json
from pathlib import Path
import re
import sqlite3
import time
import urllib.request

from .chunk_batches import read_json, read_rows
from .io import text_hash
from .retrieval_contracts import checked, require

ABSTAIN = 'Không đủ thông tin trong tài liệu được cung cấp.'
SYSTEM_PROMPT = (
    'Bạn là trợ lý tra cứu tài liệu y sinh. Chỉ trả lời dựa trên các đoạn bằng chứng được đánh số. '
    'Sau mỗi câu, ghi số của đoạn bằng chứng hỗ trợ câu đó trong ngoặc vuông, ví dụ [1] hoặc [2, 3]. '
    'Bằng chứng có thể bằng tiếng Việt, tiếng Anh hoặc tiếng Trung; luôn trả lời bằng tiếng Việt. '
    'Không thêm kiến thức ngoài bằng chứng và không suy đoán. '
    f'Nếu bằng chứng không đủ để trả lời, chỉ viết đúng câu: "{ABSTAIN}"'
)
CITATION = re.compile(r'\[(\d+(?:\s*,\s*\d+)*)\]')
SENTENCE_END = re.compile(r'(?<=[.!?。！？])\s+|\n+')


def evidence_item(chunk, score):
    require(isinstance(chunk['chunk_text'], str) and chunk['chunk_text'].strip(), 'Empty evidence text')
    return {'chunk_id': chunk['chunk_id'], 'doc_id': chunk['doc_id'], 'text': chunk['chunk_text'], 'score': float(score)}


def from_s09_review(path, top_k=8):
    """Evidence already selected and reranked by an S09 export (review/query-<id>.json)."""
    review = checked(path)
    items = [evidence_item(c, c['selection_score']) for c in review['selected_chunks'][:top_k]]
    return review['id'], review['query'], items


def build_messages(question, evidence, max_chars=12000, notes=None):
    """Whole evidence items in rank order until the character budget; text is never cut."""
    require(isinstance(question, str) and question.strip() and evidence, 'Question and evidence are required')
    blocks, used = [], 0
    for number, item in enumerate(evidence, 1):
        block = f"[{number}] (doc {item['doc_id']})\n{item['text'].strip()}"
        if blocks and used + len(block) > max_chars:
            break
        blocks.append(block)
        used += len(block)
    user = 'Bằng chứng:\n\n' + '\n\n'.join(blocks) + f'\n\nCâu hỏi: {question.strip()}' + (f'\n\n{notes}' if notes else '')
    return [{'role': 'system', 'content': SYSTEM_PROMPT}, {'role': 'user', 'content': user}], len(blocks)


def chat(base_url, model, messages, *, api_key='EMPTY', max_tokens=1024, timeout=300, **extra):
    """extra: further request fields, e.g. response_format={'type': 'json_object'}."""
    body = json.dumps({'model': model, 'messages': messages, 'temperature': 0, 'max_tokens': max_tokens, **extra}).encode()
    request = urllib.request.Request(base_url.rstrip('/') + '/chat/completions', data=body, method='POST',
                                     headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {api_key}'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    return payload['choices'][0]['message']['content'], payload.get('usage', {})


def check_citations(answer, evidence_count):
    """Split into sentences and verify each cites only evidence numbers that were shown."""
    sentences, invalid = [], set()
    for text in (s.strip() for s in SENTENCE_END.split(answer.strip())):
        if not text:
            continue
        cited = sorted({int(n) for group in CITATION.findall(text) for n in group.split(',')})
        invalid.update(n for n in cited if not 1 <= n <= evidence_count)
        sentences.append({'text': text, 'citations': [n for n in cited if 1 <= n <= evidence_count]})
    abstained = ABSTAIN.rstrip('.') in answer
    return {'sentences': sentences, 'abstained': abstained, 'invalid_citations': sorted(invalid),
            'uncited_sentences': [i for i, s in enumerate(sentences) if not s['citations'] and not abstained]}


def answer(question, evidence, llm, *, max_chars=12000, notes=None):
    messages, shown = build_messages(question, evidence, max_chars, notes)
    started = time.perf_counter()
    text, usage = llm(messages)
    seconds = time.perf_counter() - started
    check = check_citations(text, shown)
    cited = sorted({n for s in check['sentences'] for n in s['citations']})
    return {'question': question, 'answer': text, **check, 'latency_seconds': round(seconds, 3), 'usage': usage,
            'evidence': evidence[:shown],
            'cited_evidence': [{'number': n, 'chunk_id': evidence[n - 1]['chunk_id'], 'doc_id': evidence[n - 1]['doc_id']}
                               for n in cited]}


class ChunkStore:
    """Vector row ID -> verified original chunk from the stage-5 store (read-only)."""

    def __init__(self, vector_dir, chunk_dir):
        self.db = sqlite3.connect((Path(vector_dir) / 'mapping.sqlite3').resolve().as_uri() + '?mode=ro&immutable=1',
                                  uri=True, check_same_thread=False)
        self.chunk_dir = Path(chunk_dir)

    @lru_cache(maxsize=64)
    def _batch(self, number):
        return list(read_rows(self.chunk_dir / f'batch-{number:06d}'))

    def row(self, row_id):
        found = self.db.execute('SELECT language,payload FROM chunks WHERE row_id=?', (row_id,)).fetchone()
        require(found is not None, 'Vector ID has no chunk mapping')
        return found[0], json.loads(found[1])

    def chunk(self, row_id):
        _, mapping = self.row(row_id)
        document = self._batch(mapping['source_batch'])[mapping['source_row']]
        chunk = document['chunks'][mapping['chunk_order']]
        require(chunk['chunk_id'] == mapping['chunk_id'] and text_hash(chunk['chunk_text']) == chunk['text_sha256'],
                'Chunk store differs from the vector mapping')
        return chunk

    def by_id(self, chunk_id):
        found = self.db.execute('SELECT row_id FROM chunks WHERE chunk_id=?', (chunk_id,)).fetchone()
        require(found is not None, 'Unknown chunk_id')
        return self.chunk(found[0])


class DenseRetriever:
    """Live BGE-M3 search over the existing S08 FAISS index; CPU only, no rebuild."""

    def __init__(self, vector_dir, index_dir, chunk_dir, model_cache, *, threads=4, rerank_policy=None, rerank_adapter=None):
        import faiss
        from .stage10_models import CPUEncoder, CPUReranker
        state = read_json(Path(index_dir) / 'manifest.json')
        require(state['state'] == 'complete' and state['identity']['kind'] == 'ivfpq', 'Use a completed IVF-PQ index')
        self.index = faiss.read_index(str(Path(index_dir) / state['checkpoint']))
        self.index.nprobe = min(state['identity']['nprobe'], self.index.nlist)
        self.store = ChunkStore(vector_dir, chunk_dir)
        self.encoder = CPUEncoder('bge_m3', model_cache, threads=threads)
        self.reranker = CPUReranker(rerank_policy, model_cache, threads=threads) if rerank_policy else None
        if rerank_adapter:
            from .reranker_lora import attach_adapter
            attach_adapter(self.reranker, rerank_adapter)

    def search(self, question, *, top_k=8, pool=50):
        vectors, _ = self.encoder.encode([question])
        scores, ids = self.index.search(vectors, pool if self.reranker else top_k)
        hits = [(self.store.chunk(int(i)), float(s)) for i, s in zip(ids[0], scores[0]) if i >= 0]
        if self.reranker:
            # shortcut: CPU reranking of ~50 passages takes tens of seconds; move to the Colab GPU for batch runs.
            values = self.reranker.score(question, [c['retrieval_text'] for c, _ in hits], self._memory_cache())
            hits = sorted(((c, v['score']) for (c, _), v in zip(hits, values)), key=lambda x: -x[1])
        return [evidence_item(c, s) for c, s in hits[:top_k]]

    @lru_cache(maxsize=1)
    def _memory_cache(self):
        cache = sqlite3.connect(':memory:')
        cache.execute('CREATE TABLE scores(key TEXT PRIMARY KEY,payload TEXT NOT NULL)')
        return cache


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    ask = commands.add_parser('ask', help='Live dense retrieval on CPU, then a grounded answer')
    ask.add_argument('question')
    ask.add_argument('--vector-dir', type=Path, default=Path('artifacts/dense_stage8_bge_structure/merged'))
    ask.add_argument('--index-dir', type=Path, default=Path('artifacts/dense_stage8_bge_structure/index_ivfpq'))
    ask.add_argument('--chunk-dir', type=Path, default=Path('artifacts/chunks_stage5_full_structure'))
    ask.add_argument('--model-cache', type=Path, default=Path('artifacts/stage10_models'))
    ask.add_argument('--rerank', action='store_true', help='BGE reranker on CPU over the top 50 (slow)')
    ask.add_argument('--rerank-adapter', type=Path, help='LoRA adapter from reranker_lora train; implies --rerank')
    ask.add_argument('--retrieve-only', action='store_true', help='Print evidence without calling the LLM')
    batch = commands.add_parser('s09', help='Answer official queries from S09 review evidence')
    batch.add_argument('--review-dir', type=Path, default=Path('artifacts/results_stage9_hybrid_reranked/review'))
    batch.add_argument('--ids', type=int, nargs='+', required=True)
    batch.add_argument('--output', type=Path, required=True, help='JSONL; existing IDs are skipped')
    for command in (ask, batch):
        command.add_argument('--top-k', type=int, default=8)
        command.add_argument('--max-chars', type=int, default=12000)
        command.add_argument('--llm-url', default='http://localhost:8000/v1')
        command.add_argument('--model', default='Qwen/Qwen2.5-7B-Instruct-AWQ')
        command.add_argument('--api-key', default='EMPTY')
    args = parser.parse_args(argv)
    llm = lambda messages: chat(args.llm_url, args.model, messages, api_key=args.api_key)
    if args.command == 'ask':
        rerank = args.rerank or args.rerank_adapter
        policy = read_json(Path(__file__).resolve().parents[1] / 'configs/retrieval_stage9.json')['reranker'] if rerank else None
        retriever = DenseRetriever(args.vector_dir, args.index_dir, args.chunk_dir, args.model_cache, rerank_policy=policy,
                                   rerank_adapter=args.rerank_adapter)
        evidence = retriever.search(args.question, top_k=args.top_k)
        result = {'question': args.question, 'evidence': evidence} if args.retrieve_only else answer(args.question, evidence, llm, max_chars=args.max_chars)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    done = set()
    if args.output.exists():
        done = {json.loads(line)['id'] for line in args.output.read_text(encoding='utf-8').splitlines() if line.strip()}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('a', encoding='utf-8') as stream:
        for query_id in args.ids:
            if query_id in done:
                continue
            qid, question, evidence = from_s09_review(args.review_dir / f'query-{query_id}.json', args.top_k)
            require(qid == query_id, 'Review file belongs to another query')
            result = {'id': qid, **answer(question, evidence, llm, max_chars=args.max_chars)}
            stream.write(json.dumps(result, ensure_ascii=False) + '\n')
            stream.flush()
            print(json.dumps({'id': qid, 'sentences': len(result['sentences']), 'uncited': len(result['uncited_sentences']),
                              'abstained': result['abstained'], 'seconds': result['latency_seconds']}), flush=True)


if __name__ == '__main__':
    main()
