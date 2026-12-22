# RAG quickstart and runbook

Cited answers over the synthetic PetPal demo corpus, plus a local-only path for licensed reference PDFs and private notes. LangChain / LangGraph stay inside `app/src/rag/`.

## Clean-clone PetPal demo (under 10 minutes)

Works offline with the committed PetPal fixtures. Optional live models are documented at the end of this section.

```bash
git clone https://github.com/thulisa-n/qap-ai-qa-orchestrator.git
cd qap-ai-qa-orchestrator
python3 -m venv .venv
source .venv/bin/activate
pip install -r app/requirements.txt -r app/requirements-rag.txt
cp app/.env.example app/.env
# Set API_AUTH_TOKEN in app/.env to any long random string.
```

### HTTP `/rag` (offline)

```bash
export API_AUTH_TOKEN="$(grep '^API_AUTH_TOKEN=' app/.env | cut -d= -f2-)"
export QAP_RAG_OFFLINE=1
export QAP_ENABLE_API_DOCS=true
PYTHONPATH=. python -m uvicorn app.src.app:app --host 127.0.0.1 --port 8000
```

In another shell:

```bash
# Or run the demo script (ingests PetPal, prints a cited answer + a refusal):
PYTHONPATH=. QAP_RAG_OFFLINE=1 python scripts/rag_petpal_demo.py

# Manual curl equivalent:
REQ="$(cat app/rag_samples/petpal/requirements.md)"
curl -sS -X POST http://127.0.0.1:8000/rag/documents \
  -H "X-API-Key: $API_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d "$(python - <<'PY'
import json, pathlib
text = pathlib.Path("app/rag_samples/petpal/requirements.md").read_text()
print(json.dumps({
  "docId": "petpal-requirements-v2",
  "sourceName": "PetPal Appointments: Requirements v2",
  "sourceVersion": "v2",
  "sourceDate": "2026-11-02",
  "text": text,
  "licenceClass": "synthetic",
  "docType": "requirements",
}))
PY
)"

curl -sS -X POST http://127.0.0.1:8000/rag/query \
  -H "X-API-Key: $API_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"question":"What is the grooming cancellation window for PetPal?","topK":5}'

curl -sS -X POST http://127.0.0.1:8000/rag/query \
  -H "X-API-Key: $API_AUTH_TOKEN" -H "Content-Type: application/json" \
  -d '{"question":"Who won the 1998 world cup final?","topK":5}'
```

Expect a cited answer for the cancellation window (`refused: false`, non-empty `citations`) and a refusal for the world-cup question (`refused: true`, `refusalReason: no_relevant_sources`).

### Stdio MCP `qap_search_docs`

After ingesting PetPal (demo script or `/rag/documents`):

```bash
export QAP_RAG_OFFLINE=1
export QAP_MCP_TENANT=default
PYTHONPATH=. python -m app.src.rag.mcp_server
```

Call the `qap_search_docs` tool from an MCP host with query `grooming cancellation window`. The tool is read-only and does not call a language model.

### Live models (optional)

Unset `QAP_RAG_OFFLINE`. Synthetic PetPal may use Gemini (`GEMINI_API_KEY`) with Ollama fallback. Private licence classes never use Gemini (see below).

## Technique suggestions (`POST /rag/techniques`)

Read-only suggestions grounded in a **reference** tenant (licensed syllabi locally, or the committed synthetic stand-in under `app/rag_samples/reference-standin/` for offline tests and CI). Suggestions cite short quotes; uncovered targets are refused. This path never writes, decides, or changes a governance gate, and it never searches code, tickets, or generated test artifacts.

Seed the stand-in into a private index (offline), then call the API with `X-Tenant-Id: istqb-reference`:

```bash
export QAP_RAG_OFFLINE=1
export QAP_RAG_INDEX_ROOT="$(pwd)/.rag-index"
PYTHONPATH=. python - <<'PY'
from app.src.rag.service import seed_reference_standin
print(seed_reference_standin())
PY

curl -sS -X POST http://127.0.0.1:8000/rag/techniques \
  -H "X-API-Key: $API_AUTH_TOKEN" \
  -H "X-Tenant-Id: istqb-reference" \
  -H "Content-Type: application/json" \
  -d '{
    "targetType": "booking form with price bands and date limits",
    "details": "Need cases for credit bands and notice windows.",
    "maxSuggestions": 3
  }'
```

Sample covered response:

```json
{
  "refused": false,
  "refusalReason": null,
  "suggestions": [
    {
      "technique": "Boundary value analysis",
      "whyRelevant": "The reference notes on Edges of a range support this approach for the target.",
      "citations": [
        {
          "sourceName": "Synthetic Technique Stand-in Guide",
          "sourceVersion": "v1.0",
          "sectionId": "4.3",
          "sectionTitle": "Edges of a range",
          "recordId": "FL-4.3.1",
          "quote": "For numeric or date limits, place cases on the lowest allowed value"
        }
      ]
    }
  ],
  "provider": {"name": "offline", "model": "offline", "fallbackUsed": false}
}
```

Sample refusal (uncovered target):

```json
{
  "refused": true,
  "refusalReason": "model_declined",
  "suggestions": [],
  "provider": {"name": "offline", "model": "offline", "fallbackUsed": false}
}
```

Request fields: `targetType` (required), optional `details`, optional `maxSuggestions` (1–5, default 3). Synthetic demo tenants are rejected (`422`).

### MCP `qap_suggest_test_techniques`

Same read-only behaviour as the HTTP route. With `QAP_RAG_OFFLINE=1` and a seeded reference index:

```bash
export QAP_RAG_OFFLINE=1
export QAP_MCP_TENANT=istqb-reference
PYTHONPATH=. python -m app.src.rag.mcp_server
```

Call `qap_suggest_test_techniques` with `targetType` (and optional `details` / `maxSuggestions`). The tool lists beside `qap_search_docs`.

### Read-only `reference_lookup` (v2 import boundary)

The core loop may import only `app.src.rag.reference_lookup` from the RAG package:

```python
from app.src.rag.reference_lookup import qap_suggest_test_techniques

payload = qap_suggest_test_techniques(
    "booking form with price bands and date limits",
    details="Credit bands and notice windows",
    max_suggestions=3,
)
```

LangChain / LangGraph stay inside `app/src/rag/`. `app/tests/test_import_boundary.py` enforces the boundary. Governance policy files remain the source of truth for gates.

### Technique-suggestion evals (local)

Labelled set: `evals/rag/techniques_questions.jsonl` (covered, uncovered, near-miss, planted-instruction) against `app/rag_samples/reference-standin/` only — no syllabus text.

```bash
# Offline pytest (NetworkGuard / fakes; no live network)
PYTHONPATH=. python -m pytest app/tests/test_rag_techniques_eval.py -q

# Optional live Promptfoo gate (needs GEMINI_API_KEY; 8 live calls)
export GEMINI_API_KEY=your_key_here
export PYTHONPATH=.
npm ci --prefix evals
npx --prefix evals promptfoo eval -c evals/rag_techniques.promptfooconfig.yaml --max-concurrency 1
```

CI runs the technique Promptfoo config additively from `.github/workflows/llm-evals.yml` when the `rag` path filter matches (same Gemini secret as the PetPal RAG gate).

## Local ISTQB / private notes

Licensed syllabi and owner notes stay on your machine. They are never committed.

1. Create `data/private/istqb/` (already gitignored via `data/private/`).
2. Download the CTFL PDF **manually** from the page linked in `app/rag_manifest/istqb_manifest.json` (`pageUrl` / `downloadUrl`). Do not commit the file.
3. Hash it:

```bash
PYTHONPATH=. python -m app.src.rag.manifest_hash data/private/istqb/your-file.pdf
```

4. If the digest matches the manifest row, ingest:

```bash
PYTHONPATH=. python -m app.src.rag.ingest_local \
  --licence-class licensed_reference \
  data/private/istqb/your-file.pdf
```

5. Provider policy: `licensed_reference` and `owner_private` tenants use **Ollama only**. Gemini is refused even when a key is set.
6. Copyright: the syllabus notice allows short extracts for non-commercial use with the source acknowledged. Quotes are capped in the answer graph; do not paste large extracts into the repo, CI logs, or public issues.

### Weekly version watcher

`.github/workflows/istqb-version-watch.yml` runs on a Monday schedule (04:00 UTC / 06:00 SAST) and on `workflow_dispatch`. It:

- reads `robots.txt` and obeys it
- GETs the CTFL **page** only (descriptive User-Agent, 20s timeout, one retry on timeout/5xx; no retry loop on 403/429)
- compares the listed syllabus version with the manifest `current` row
- on a **new** version: updates only `app/rag_manifest/istqb_manifest.json` (`sha256: null`), opens a review PR, and tells you to download the PDF by hand
- on failures: job-summary warning only (no issue, no guessed manifest edits)

It never downloads the PDF and never uploads page HTML as an artifact.

## Optional Langfuse tracing

Self-hosted Langfuse is optional. CI never starts it.

- Set all three: `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` (for example `http://localhost:3000`).
- If any is unset, or the host is unreachable within about two seconds, tracing stays off. Answers and refusals are unchanged.
- `RAG_TRACE_PRIVATE_CONTENT` defaults off. Private tenants send metadata and timings only unless you set it to `1` / `true` / `yes`.
- Keep Langfuse’s own `.env` outside this repo. Start the stack only when you need traces; stop it afterwards.
