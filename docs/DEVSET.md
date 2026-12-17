# Silver dev set (`vibiomir/devset.py`)

The competition gives no labels for its 1,200 queries, so every change to retrieval or
generation needs a local yardstick. This builds one from the corpus itself:

```mermaid
flowchart LR
    S[sample<br/>600 chunks, CPU] --> G[generate<br/>LLM writes a Vietnamese question]
    G --> P[judge: pool<br/>BGE-M3 top 10 + seed, CPU]
    P --> J[judge: labels<br/>LLM-as-a-judge 0/1/2]
    J --> C[compile<br/>benchmark.json]
    J --> H[review<br/>blind human sample → kappa]
    C --> E[evaluate<br/>P/R/F2 on dev]
```

| Step | What it guarantees |
|---|---|
| `sample` | 60% Vietnamese, 30% Chinese, 10% mixed-script chunks of 80–512 tokens, seeded and reproducible |
| `generate` | One question per chunk, written in the style of three random official queries (style only). Kept only if the model's `answer_quote` occurs verbatim in the chunk; chunks without medical content are marked `unusable` |
| `judge` | Each question is retrieved against the real index; the judge labels every pooled chunk: 2 answers, 1 partial, 0 not relevant |
| `compile` | A question survives only if the judge gives its own seed chunk a 2. Gold chunks are all label-2 chunks in the pool; `judged_docs` is the whole pool |
| `review` | Blind CSV (no judge labels), stratified by label; `--agreement` reports exact agreement, Cohen's kappa (3-class and relevant/not) and the confusion matrix |
| `evaluate` | Live dense retrieval on one split, scored by `retrieval_evaluation.score` with the LCS ≥ 0.4 chunk rule |

Splits are by seed document (60/20/20 train/dev/holdout), so a document never feeds two
splits through its seed. Tune on `dev`, report on `holdout` once, keep `train` for
fine-tuning (step 4).

## Run

All steps write to `runs/devset/` and resume where they stopped. `generate` and `judge`
need the LLM endpoint from `colab/vllm_server.ipynb`; everything else is CPU.

```bash
python -m vibiomir.devset sample                       # ~2 min, done once
python -m vibiomir.devset generate --llm-url $URL/v1 --api-key $KEY
python -m vibiomir.devset judge    --llm-url $URL/v1 --api-key $KEY
python -m vibiomir.devset compile
python -m vibiomir.devset review                       # writes review.csv for people
python -m vibiomir.devset evaluate --split dev
```

Fill `human_label` (0/1/2) in `runs/devset/review.csv`, then:

```bash
python -m vibiomir.devset review --agreement
```

A different judge model is a different `--model`/`--llm-url` on the `judge` step; the
model name is stored with every label.

### LLM steps on Colab (`colab/devset_step0.ipynb`)

The notebook runs vLLM on the Colab GPU (localhost only, no tunnel) and the LLM steps
there; the retrieval pool needs the 5.5M-chunk index, so that one command runs locally
in the middle of the session:

1. Local: `zip -j runs/devset/step0_inputs.zip runs/devset/seeds.jsonl Data/official/ViBioMIR/query.parquet`, upload it.
2. Colab: `generate`, download `questions.jsonl` into `runs/devset/`.
3. Local: `python -m vibiomir.devset retrieve` (pools only, ~1 s per question), upload `runs/devset/pools.jsonl`.
4. Colab: `judge`, `compile`, `review`, download `step0_results.zip` and unzip it into `runs/devset/`.

Building the pool on Colab from each seed's 64 nearest chunks (no index upload) was
tried and dropped: its top 10 shared only 32 % with the full-index top 10 on 40 test
questions, so labels would not cover what the retriever returns.

## Known limits

- Questions come from single chunks, so they are shorter and more literal than the
  official queries, which are often long patient narratives. Scores here are a proxy.
- The pool comes from one retriever. Another retriever will surface chunks nobody
  judged; unjudged is not the same as irrelevant. Re-run `judge` with that retriever's
  pool before comparing.
- Generator and judge default to the same model, which can favour its own questions.
  Use a second model for `judge` and check agreement against the human sample.
- `benchmark.json` stays `human_reviewed: false`, so `retrieval_evaluation compare-runs`
  refuses it by design; `score` and `paired_bootstrap` work on it directly.
