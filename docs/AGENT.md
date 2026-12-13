# Query understanding, agent and MCP server

The official queries are often long patient narratives: 521 contain numbers, 162 are
about children, 117 about pregnancy, 76 contain negation and 473 mention several
topics (rule-based counts from the query analysis on `improve`). This step makes those
parts explicit without ever rewriting the question.

## Query understanding (`vibiomir/query_understanding.py`)

The LLM returns a main topic, up to three facets (separate things being asked) and
constraints: population, negation, measurement, time, medication. **Every value must be
an exact substring of the question**; anything else is dropped and counted in `dropped`.
Facets carry `start`/`end` offsets and pass `stage9_core.validate_facets`, the same
check the competition pipeline uses.

```bash
python -m vibiomir.query_understanding --llm-url $URL/v1 --api-key $KEY
```

writes `runs/query_analysis/analysis.jsonl` for all 1,200 official queries and
`facets.json` in the format `python -m vibiomir.stage9_pipeline prepare --facets-file`
reads. Using it in S09 also needs one candidate branch per facet (a dense search over the
facet texts, configured in `configs/retrieval_stage9.json`); that run is not done yet.

## Agent (`vibiomir/agent.py`)

```mermaid
flowchart LR
    A[analyze<br/>facets + constraints] --> R[retrieve<br/>original + each facet, RRF]
    R --> G[generate<br/>answer with citations,<br/>constraints as a reminder]
    G -->|abstained, uncited sentence,<br/>invalid citation or facet<br/>without cited evidence| R
    G -->|otherwise, or 2 attempts| E[end]
```

- The fused pool keeps which branch found each passage, so the check can tell whether
  every facet ended up with cited evidence.
- A retry goes deeper (top-k + 8 per branch) and orders evidence as: what the last
  answer cited, then passages it has not seen, then the rest, so new evidence fits in
  the prompt budget.
- Constraints are added to the prompt as quotes from the question ("đối tượng: Bé 2
  tháng | phủ định: không bị sốt"), not as new facts.
- If analysis fails, the agent continues with the original question only.
- `trace` records every node, pool size and retry reason.

Nodes are plain functions over an injected `llm` and `search`; `build_graph` wires them
into a LangGraph `StateGraph`.

### Compare with plain RAG on the dev set

```bash
python -m vibiomir.answer_eval --tag rag   answer --llm-url $URL/v1 --api-key $KEY
python -m vibiomir.answer_eval --tag agent answer --agent --llm-url $URL/v1 --api-key $KEY
for t in rag agent; do
  python -m vibiomir.answer_eval --tag $t judge --llm-url $URL/v1 --api-key $KEY
  python -m vibiomir.answer_eval --tag $t report
done
```

Compare `ANSWER_REPORT_dev_rag.json` and `ANSWER_REPORT_dev_agent.json`: failure
layers, faithfulness, abstention and latency (the agent makes 2–3 LLM calls per question
instead of 1). Silver dev questions come from single chunks and rarely have several
facets, so also read the agent's answers on multi-facet official queries.

## MCP server (`vibiomir/mcp_server.py`)

Three tools over stdio:

| Tool | Needs LLM | Returns |
|---|---|---|
| `search_medical_documents(query, top_k)` | No | Original passages with `doc_id`, `chunk_id`, score |
| `analyze_medical_question(question)` | Yes | Facets and constraints as exact quotes |
| `answer_medical_question(question)` | Yes | Agent answer, citations, evidence, trace |

Claude Code, from the repository root:

```bash
claude mcp add vibiomir -e VIBIOMIR_LLM_URL=$URL/v1 -e VIBIOMIR_LLM_API_KEY=$KEY -- .venv/bin/python -m vibiomir.mcp_server
```

Claude Desktop (`claude_desktop_config.json`):

```json
{"mcpServers": {"vibiomir": {
  "command": "/path/to/ViBioMIR/.venv/bin/python",
  "args": ["-m", "vibiomir.mcp_server"],
  "cwd": "/path/to/ViBioMIR",
  "env": {"VIBIOMIR_LLM_URL": "https://<tunnel>/v1", "VIBIOMIR_LLM_API_KEY": "<key>",
          "VIBIOMIR_ARTIFACTS": "/path/to/artifacts"}}}}
```

The first call loads BGE-M3 and the FAISS index (~10 s, ~2.5 GB RAM).
