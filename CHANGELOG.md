# Changelog

All notable changes to this project are documented in this file.

## 2026-12 - Technique-suggestion evals and docs

- Added labelled technique-suggestion eval questions (`evals/rag/techniques_questions.jsonl`) and retrieval floors against the synthetic stand-in reference corpus.
- Added offline pytest coverage (`app/tests/test_rag_techniques_eval.py`) for retrieval floors, citations, quote limits, and refusals (no live network).
- Added Promptfoo technique-suggestion gate (`evals/rag_techniques.promptfooconfig.yaml`, 8 live calls) and wired it additively into `llm-evals.yml`.
- Documented `POST /rag/techniques`, MCP `qap_suggest_test_techniques`, `reference_lookup`, and how to run the technique evals in `docs/rag.md` / README.

## 2026-03 - ISTQB CTFL version watcher and RAG docs

- Added a page/version-only ISTQB CTFL watcher (`app/src/rag/istqb_watcher.py`) and weekly GitHub Actions workflow (no PDF download).
- Added offline synthetic HTML fixture tests for the watcher and a `manifest_hash` CLI reminder path.
- Added `docs/rag.md`, a PetPal demo script (`scripts/rag_petpal_demo.py`), and a concise README RAG section.

## 2026-03 - Agentic Compliance Platform Milestone

- Added governance source-of-truth policy layer (`istqb` + org policy) with automation gating.
- Added critic, validator, and remediation decision stages in full QA flow.
- Added durable async job tracking (SQLite) with status and trace endpoints:
  - `GET /jobs/{jobId}`
  - `GET /jobs/{jobId}/trace`
  - `GET /jobs`
- Added closed-loop feedback analysis with optional Jira auto-comment.
- Added branch/context issue-key inference for feedback auto-comment mode.
- Added hybrid PKI mode:
  - `GET /pki/discover` (`demo|real_pki` stub)
  - `POST /pki/validate-profile`
- Added Docker runtime (`Dockerfile`, `docker-compose.yml`) and persistent job volume.
- Hardened CI security posture:
  - explicit `test_security.py` execution
  - `bandit` + `pip-audit` scans
  - blocking on `main`, non-blocking on feature/PR branches
- Added CI trace artifact uploads for transparent debugging in GitHub Actions.
- Expanded operational docs:
  - Jira rules (A/B/C) with deterministic payloads
  - closed-loop runbook
  - CI notification setup
  - go-live checklist
  - PKI hybrid mode guide
  - docs index
