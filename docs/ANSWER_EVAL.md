# Answer evaluation (`vibiomir/answer_eval.py`)

Measures the generated answers on the silver dev set from [DEVSET.md](DEVSET.md):
are they grounded in the evidence, do they answer the question, and where does each
failure start.

```mermaid
flowchart LR
    B[benchmark.json<br/>dev split] --> A[answer<br/>retrieve top 8 + LLM answer]
    A --> J[judge<br/>each cited sentence vs its evidence<br/>answer relevance 0/1/2]
    J --> R[report<br/>metrics, failure layers, slices]
```

## Metrics

| Metric | Definition |
|---|---|
| `context_recall_retrieved` | Share of questions with at least one gold chunk in the retrieved top-k |
| `context_recall_shown` | Same, for the evidence that fit the prompt budget |
| `context_precision_shown` | Mean share of shown evidence that is gold |
| `faithfulness` | Per answer: supported sentences / all sentences. Uncited sentences count as unsupported; `partial` does not count as supported |
| `hallucination_rate` | Share of answers with at least one unsupported or uncited sentence |
| `answers_with_invalid_citations` | Share of answers citing an evidence number that was not shown |
| `answer_relevance` | Judge label 0/1/2 scaled to 0–1; it does not judge medical correctness |
| `abstention_rate` | Share of answers that said "Không đủ thông tin…" |
| latency p50/p95 | Wall time of the LLM call, from the client |

Faithfulness checks each cited sentence against only the passages it cites, so it
measures citation faithfulness, not just "something in the context says this".

## Failure layers

Each question gets the first layer where it fails, in pipeline order:

| Layer | Meaning | Where to fix |
|---|---|---|
| `retrieval_miss` | No gold chunk in the retrieved top-k | Retriever, hybrid BM25, reranker, query understanding |
| `context_budget` | Gold retrieved but cut by `--max-chars` | Prompt budget, evidence ordering, reranking |
| `wrong_abstain` | Gold shown but the model abstained | Prompt, model |
| `unfaithful` | Any unsupported or uncited sentence | Prompt, model, decoding, citation format |
| `off_topic` | Grounded but does not answer the question | Prompt, query understanding |
| `correct_abstain` | No gold retrieved and the model abstained | Not a generation error |
| `ok` | None of the above | |

`answer_failures_<split>.csv` lists every non-`ok` question with its answer for reading.
Slices by evidence language and intent are in `ANSWER_REPORT_<split>.json`.

## Run

```bash
python -m vibiomir.answer_eval answer --llm-url $URL/v1 --api-key $KEY      # dev split by default
python -m vibiomir.answer_eval judge  --llm-url $URL/v1 --api-key $KEY      # a second model here reduces self-preference
python -m vibiomir.answer_eval report
```

All steps resume from their JSONL files in `runs/devset/`. `report` also writes
`ragas_<split>.jsonl` with the column names the `ragas` library expects
(`question`, `answer`, `contexts`, `ground_truths`), to compare these numbers with
RAGAS on Colab.

## Known limits

- Judge labels are model output. Read a sample of `claims_<split>.jsonl` and the
  failure CSV before trusting the numbers, and keep the judge model fixed across runs
  you compare.
- Sentence splitting is rule-based; a long sentence with one citation is judged as one claim.
- `answer` uses the dense retriever only; compare retrievers on the same split and judge.
