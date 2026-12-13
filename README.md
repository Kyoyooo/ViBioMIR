# ViBioMIR — Grounded answers over multilingual biomedical retrieval

Vietnamese medical questions, evidence in Vietnamese, English and Chinese. This branch
keeps the retrieval system from the ViBioMIR competition and adds a generation layer
that answers in Vietnamese and cites the original evidence passage it used.

This is the slim `rag` branch. Corpus audit, cleaning, chunking, ICD tagging and the
competition reports live on [`main`](https://github.com/Kyoyooo/ViBioMIR/tree/main);
the Qwen/E5 multi-retriever experiments and the Stage-3 submission package live on
[`improve`](https://github.com/Kyoyooo/ViBioMIR/tree/improve).

## Pipeline

```mermaid
flowchart LR
    Q[Vietnamese question] --> E[BGE-M3 query vector<br/>CPU]
    E --> F[FAISS IVF-PQ<br/>5,512,624 chunks]
    F --> R[BGE reranker<br/>optional]
    R --> P[Numbered evidence<br/>original chunk_text]
    P --> L[LLM via vLLM<br/>OpenAI-compatible API]
    L --> C[Citation check<br/>sentence → chunk_id/doc_id]
```

| Part | Code | Runs on |
|---|---|---|
| Dense index and candidates (S08) | `vibiomir/dense_*.py` | Built once on Colab; searched on CPU |
| BM25 / TF-IDF (S07) | `vibiomir/lexical_*.py`, `native/` | CPU |
| Fusion, reranking, doc/chunk selection (S09) | `vibiomir/stage9_*.py` | CPU + Colab GPU |
| Local P/R/F2 with the LCS ≥ 0.4 rule, paired bootstrap | `vibiomir/retrieval_evaluation.py` | CPU |
| Grounded answers with checked citations | `vibiomir/rag.py` | CPU client + LLM endpoint |
| Silver dev set: generated questions, LLM judge, human sample | `vibiomir/devset.py`, `colab/devset_step0.ipynb`, [docs/DEVSET.md](docs/DEVSET.md) | Colab GPU for the LLM steps, CPU for retrieval |
| Answer evaluation: faithfulness, relevance, failure layers | `vibiomir/answer_eval.py`, [docs/ANSWER_EVAL.md](docs/ANSWER_EVAL.md) | CPU + LLM endpoint |
| Query analysis (facets, constraints as exact quotes), LangGraph agent, MCP server | `vibiomir/query_understanding.py`, `agent.py`, `mcp_server.py`, [docs/AGENT.md](docs/AGENT.md) | CPU + LLM endpoint |
| LoRA fine-tuning of the BGE reranker on ViMedAQA + ViHealthQA (+ silver), bootstrap comparison with the base model | `vibiomir/reranker_lora.py`, `vibiomir/hf_rerank.py`, `colab/reranker_lora.ipynb`, [docs/RERANKER_LORA.md](docs/RERANKER_LORA.md) | Colab GPU (CPU for export) |
| LLM server | `colab/vllm_server.ipynb` | Colab GPU |

The generator never edits evidence. Each answer sentence must cite evidence numbers;
`rag.py` reports sentences without a citation, citations to evidence that was not shown,
and explicit abstentions ("Không đủ thông tin…"). Generated answers are not competition
submissions.

## Competition result

Private submission `submission_17.zip`: dense BGE-M3 top 500 → BGE reranker top 400 →
120 docs / 120 chunks. Reported score **FINAL_SCORE 0.1706** (docs F2 0.2534, chunks F2
0.0877). The task definition is in [docs/BAI_TOAN_VIBIOMIR.md](docs/BAI_TOAN_VIBIOMIR.md).

## Quick start

Python 3.11+. The processed artifacts (chunks, vectors, FAISS index, model cache) are
large and stay outside git; link them into the repository root.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ln -s /path/to/artifacts artifacts      # chunks_stage5_full_structure, dense_stage8_bge_structure, stage10_models
python -m unittest discover -s tests
```

Retrieval only (CPU, about 10 s and 2.5 GB RAM per question):

```bash
python -m vibiomir.rag ask "Cần làm gì đối với tình trạng tắc nghẽn đường tiết niệu do sỏi thận?" --retrieve-only
```

Full answer: run `colab/vllm_server.ipynb` on a GPU runtime. Its last cell prints the
exact command with the tunnel URL and API key:

```bash
python -m vibiomir.rag ask "<câu hỏi>" --llm-url https://<tunnel>.trycloudflare.com/v1 --api-key <key>
```

Answer official queries from saved S09 evidence (JSONL, resumable):

```bash
python -m vibiomir.rag s09 --ids 1 2 3 --output runs/answers.jsonl --llm-url ... --api-key ...
```

## Repository layout

```text
vibiomir/   retrieval, reranking, evaluation and RAG code
tests/      offline tests (no GPU, no model download)
configs/    S07/S08/S09 settings
colab/      GPU notebooks: dense encoding, reranking, vLLM server
native/     optional C++ helper for the BM25 postings scan
docs/       task definition and S07–S09 runbooks
```

## Next steps

1. ~~Labeled dev set~~: done, see [docs/DEVSET.md](docs/DEVSET.md). Run it and fill the human review sample.
2. ~~Answer evaluation~~: done, see [docs/ANSWER_EVAL.md](docs/ANSWER_EVAL.md).
3. ~~Query understanding, agent, MCP~~: done, see [docs/AGENT.md](docs/AGENT.md).
4. ~~LoRA fine-tuning of the reranker~~: done, see [docs/RERANKER_LORA.md](docs/RERANKER_LORA.md).
5. Serving: vLLM latency/throughput benchmarks; IVF-PQ recall vs exact search.
