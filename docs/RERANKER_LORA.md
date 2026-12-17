# LoRA fine-tuning of the reranker (`vibiomir/reranker_lora.py`, `vibiomir/hf_rerank.py`)

Adapts the pinned `BAAI/bge-reranker-v2-m3` (the reranker in the competition pipeline)
to Vietnamese medical questions with a LoRA adapter, trained on labelled Vietnamese
medical QA from Hugging Face and, optionally, the silver train split from
[DEVSET.md](DEVSET.md), and compares it with the base model.

## Hugging Face data (`hf_rerank.py`)

| Dataset | Rows (train / test) | Query | Positive passage | Same-source key |
|---|---|---|---|---|
| [tmnam20/ViMedAQA](https://huggingface.co/datasets/tmnam20/ViMedAQA) (`all`) | 39,881 / 2,217 | Medical question written from a YouMed article | Article section title + paragraph | `article_url` |
| [tarudesu/ViHealthQA](https://huggingface.co/datasets/tarudesu/ViHealthQA) | 7,009 / 2,013 | Patient question | Doctor's answer | `link` |

Neither card states a license; fine for research, check before other use.

- Passages are deduplicated by normalized text within each split.
- Hard negatives: BGE-M3 (pinned revision) top 60 over the same split's passages,
  skipping the top 5 ranks and every passage from the same article/page, then 7 sampled.
- Test: up to 1,000 questions per dataset, BGE-M3 top 20 over the test passages as
  candidates (the gold passage is added if missing), one labelled answer per question.
  Other passages from the same article are left unlabelled (`judged_docs` excludes them).
- Output in `runs/hf/`: `train_rows_<name>.jsonl`, `benchmark_<name>_test.json`,
  `candidates_<name>_test.jsonl`, `HF_DATA.json`; the same formats as the silver files.

On a 10-question ViHealthQA test sample the base reranker was already 10/10 at top 1,
so the room for gains there may be small; the full test split will show.

```mermaid
flowchart LR
    D[benchmark.json, pools, judgments] --> X[export, local CPU<br/>retrieval_text, top-50 dense candidates]
    X --> T[train, Colab GPU<br/>LoRA r16 on q/k/v + head]
    T --> E[evaluate<br/>dense order vs base vs LoRA<br/>paired bootstrap]
    E --> A[adapter ~14 MB<br/>rag ask --rerank-adapter]
```

## Data

| | Source |
|---|---|
| Query | Generated question (train split only; split by source document, so dev documents never appear as seeds in training) |
| Positive | Every pool chunk the judge labelled 2, including the seed chunk |
| Hard negative | Pool chunks (BGE-M3 top 10 for that question) the judge labelled 0 |
| Left out | Label 1 (partly relevant) |
| Input text | `retrieval_text` (title + heading + chunk), the same text the reranker sees in S09 |

Negatives are only chunks the judge has seen, so no unjudged relevant chunk is trained
as a negative. One group per positive: the positive and 7 negatives (sampled with
replacement when a question has fewer). Loss: softmax cross-entropy over the group's
logits, target = the positive.

## Training

LoRA rank 16, alpha 32, dropout 0.1 on attention `query`/`key`/`value`; PEFT also
trains the classification head. AdamW 2e-4, warm-up 10 % then linear decay, 2 epochs,
2 groups × 8 accumulation steps, bf16 on L4/A100 or fp16 on T4, gradient
checkpointing. `TRAINING_MANIFEST.json` records the base revision, settings, loss per
epoch, data hashes and versions.

## Comparison

`evaluate` reranks the same candidates with the base model and each adapter, takes the
top-k chunks, and scores them with the local scorer (`retrieval_evaluation.score`, LCS
≥ 0.4). Every run is compared with `base` by paired bootstrap (1,000 resamples over
questions). `decision.<run>.adopt` is true only when the 95 % interval is above zero
at one level (document or chunk) and below zero at none. `dense_order` (no reranking)
is reported for reference.

| `--candidates` | What it measures | Bias |
|---|---|---|
| `pool` | Ordering of the judged pool (top 10 + seed) | None: every candidate is judged, but the task is easier than real retrieval |
| `dense` | Reranking the BGE-M3 top 50 | Chunks outside the judged pool count as non-relevant; this lowers every reranker against `dense_order`, whose top 10 is fully judged. `unjudged_documents_retrieved` shows how much |

## Run

```bash
python -m vibiomir.reranker_lora export                       # local, ~1 s per dev question
cd runs/devset && zip -r rerank_data.zip benchmark.json rerank/train_rows.jsonl rerank/candidates_*.jsonl
```

Then `colab/reranker_lora.ipynb`: builds the HF data on the GPU, optionally adds the
silver rows (`USE_SILVER`), trains, compares on both HF test sets (top 1 and top 5) and
the silver dev set, and downloads the adapter. Locally, the same steps are:

```bash
python -m vibiomir.hf_rerank --out runs/hf                    # GPU recommended
python -m vibiomir.reranker_lora train --rows runs/hf/train_rows_vimedaqa.jsonl --rows runs/hf/train_rows_vihealthqa.jsonl \
    --rows runs/devset/rerank/train_rows.jsonl --epochs 1
python -m vibiomir.reranker_lora evaluate --benchmark runs/hf/benchmark_vimedaqa_test.json \
    --candidates-file runs/hf/candidates_vimedaqa_test.jsonl --adapter lora=runs/devset/rerank/lora --top-k 1
```

To use the adapter locally:

```bash
python -m vibiomir.rag ask "..." --rerank-adapter runs/devset/rerank/lora
python -m vibiomir.reranker_lora evaluate --candidates pool --adapter lora=runs/devset/rerank/lora   # CPU works, slower
```

## Known limits

- The silver training set is small (~60 % of a few hundred confirmed questions); the
  HF data carries the bulk. The HF passages are Vietnamese only, while ViBioMIR
  evidence is also English and Chinese, so check the silver dev comparison too.
- Labels come from an LLM judge. The adapter learns that judge's notion of relevance;
  check the human agreement (`devset review --agreement`) first.
- Generated questions are shorter and closer to the passage wording than official
  queries, so a gain on dev may be smaller on the official queries; check it there
  with the S09 pipeline too.
- Holdout is untouched by train/evaluate defaults. Use it once, with `--split holdout
  --candidates pool`, for the final configuration.
