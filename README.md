# ViBioMIR — Grounded answers over multilingual biomedical retrieval

Vietnamese medical questions, evidence in Vietnamese, English and Chinese. The project
keeps the retrieval system from the ViBioMIR competition and adds a generation layer
that answers in Vietnamese and cites the original evidence passage it used, an
evaluation set built with an LLM judge, an agent with an MCP server, and LoRA
fine-tuning for the reranker.

Corpus audit, cleaning, chunking, ICD tagging and the competition reports were removed
to keep the repository small; they remain at commit
[`72fb7fa`](https://github.com/Kyoyooo/ViBioMIR/tree/72fb7fa38127bfbd099aa4ba1386252799a80a0b).
The Qwen/E5 multi-retriever experiments and the Stage-3 submission package live on
[`improve`](https://github.com/Kyoyooo/ViBioMIR/tree/improve).

## Stack

| Area | Tools |
|---|---|
| Retrieval | BGE-M3 dense vectors, FAISS IVF-PQ (5.5M chunks), BM25/TF-IDF (pyvi, jieba), RRF fusion |
| Reranking | `BAAI/bge-reranker-v2-m3`, LoRA adapters with PEFT |
| Generation | Qwen2.5-7B-Instruct (AWQ) served by vLLM, OpenAI-compatible API |
| Agent | LangGraph (analyse → retrieve → answer → check → retrieve again), MCP server with FastMCP |
| Evaluation | LLM-as-a-judge, claim-level faithfulness, hallucination and citation checks, RAGAS export, Cohen's kappa against human labels, paired bootstrap |
| Data | Official ViBioMIR corpus; ViMedAQA and ViHealthQA from Hugging Face for reranker training |
| Compute | CPU for retrieval and evaluation, Colab GPU for vLLM and training |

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

## Local results

Silver dev set (questions generated from corpus chunks and labelled by Qwen2.5-7B, not
yet checked by people): 121 confirmed questions, 24 in the dev split. The judge gave the
middle label to two thirds of pairs, so few questions survived; see
[docs/DEVSET.md](docs/DEVSET.md).

| Ranking on dev (24 questions) | Doc F2 | Chunk F2 |
|---|---|---|
| Dense BGE-M3, top 10 | 0.547 | 0.528 |
| Dense order, top 5 of the judged pool | 0.418 | 0.380 |
| BGE reranker, top 5 of the judged pool | 0.645 | 0.617 |

Recall is optimistic: only the judged pool (dense top 10 plus the seed chunk) can be
relevant. The LoRA reranker and the answer evaluation have not been run on a GPU yet.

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
colab/      GPU notebooks: dense encoding, reranking, vLLM server, silver labels, LoRA
native/     optional C++ helper for the BM25 postings scan
docs/       task definition, S07–S09 runbooks, dev set, answer evaluation, agent, LoRA
```

## Next steps

Done: labelled dev set, answer evaluation, agent and MCP, LoRA training code.

1. Fill `human_label` in `runs/devset/review.csv` and run `devset review --agreement`
   to measure how far the judge can be trusted.
2. Loosen the judge's rule for label 2 or use a larger judge, then relabel; 121
   questions are too few for stable comparisons.
3. Run `answer_eval` for plain RAG and for the agent on the dev split.
4. Serving: vLLM latency/throughput benchmarks; IVF-PQ recall vs exact search.
5. LoRA training on Colab (`colab/reranker_lora.ipynb`), postponed.
