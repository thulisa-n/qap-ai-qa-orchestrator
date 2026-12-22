# QAP AI QA Engine
AI QA orchestration platform that converts Jira Acceptance Criteria into governed test artifacts, automation recommendations, and feedback-loop actions.

[![CI](https://github.com/thulisa-n/qap-ai-qa-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/thulisa-n/qap-ai-qa-orchestrator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.13-blue.svg)](app/requirements.txt)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED.svg)](Dockerfile)
[![Playwright](https://img.shields.io/badge/Playwright-tests-2EAD33.svg)](playwright-tests)

## Quick Links
- [Quickstart](#quickstart)
- [Docker Quickstart](#docker-quickstart)
- [RAG (PetPal demo)](#rag-petpal-demo)
- [Core Endpoints](#core-endpoints)
- [Documentation Index](docs/index.md)
- [RAG runbook](docs/rag.md)
- [Go-live Checklist](docs/go-live-checklist.md)
- [Implementation Checklist](docs/implementation-checklist.md)
- [Demo Video](docs/ai-qa-demo.mov)

## What This Is (10 seconds)
QAP is an **AI QA orchestration platform** for teams using Jira + CI/CD:
- turns acceptance criteria into structured QA scenarios
- recommends automation coverage with risk/governance gates
- generates Playwright starter artifacts
- closes the loop by classifying failed CI runs and feeding actions back to Jira

This repository is intentionally focused on **QA orchestration and governance**. PKI-related endpoints are kept as an experimental extension (see [Product Scope](#product-scope)).

## Use Cases
- Jira -> automated QA scenario generation from acceptance criteria
- Governance-based automation decisions (allow/block with policy rationale)
- CI failure triage and closed-loop Jira feedback comments
- QA audit trail and traceability (`/jobs/{id}/trace`, `/healing/sessions`)

## Why This Matters
Without a governed QA orchestration layer, teams often hit:
- delayed releases from manual test design and triage bottlenecks
- poor or uneven test coverage across fast-moving backlog items
- flaky pipelines with limited context for the next action
- repeated QA effort and weak traceability for audits/reviews

QAP reduces these risks while preserving human QA control through critic, validator, remediation, and policy gates.

## Who This Is For
- QA engineers moving into AI-assisted automation workflows
- engineering teams using Jira and CI/CD who need governance over AI output
- platform/devops teams needing traceable quality decisions and audit-ready history

## Where QAP Fits in Real Teams
- Agile teams using Jira to manage acceptance-criteria-driven delivery
- CI/CD pipelines running Playwright that need automated triage + feedback loops
- QA teams scaling automation without losing governance controls
- DevOps/platform environments that require traceable quality decisions

## Product Scope
### Core product (primary identity)
- Jira-triggered QA orchestration
- scenario + Playwright generation
- critic/validator/remediation/governance gates
- async jobs, traceability, explain-decision, healing sessions
- closed-loop feedback from CI failures to Jira

### Experimental extension
- PKI profile endpoints (`/pki/*`) are marked as cross-domain extension experiments, not primary product scope.

## Demo in 60 Seconds
1. Move a Jira issue to `In QA`.
2. Jira Automation calls `POST /jira/full-qa-flow-async`.
3. QAP posts:
   - AI-generated test scenarios
   - Critic validation (scenario/playwright quality score + recommendations)
   - Acceptance Criteria coverage report (`covered`/`missing`)
   - AI QA Agent decision (automation recommendation + risk)
4. QAP writes Playwright skeleton files and can create a linked automation task.
5. QA reviews and approves implementation direction.

## End-to-End Proof (Input -> Output)
Example input:
- Jira AC: "Valid credentials allow login and redirect to dashboard. Invalid credentials show clear error."

Example QAP output:
- 5+ structured test scenarios
- coverage report (for example `0.8`)
- critic + validator + governance decisions
- automation recommendation with risk rationale
- generated Playwright file path (for example `tests/auth/login.spec.js`)
- traceable job state via `/jobs/{jobId}`, `/jobs/{jobId}/trace`, and `/jobs/{jobId}/explain-decision`

This is the main "proof moment" for reviewers: requirement -> governed decision chain -> executable automation artifact.

Example decision output snippet:
```json
{
  "coverageReport": { "score": 0.8 },
  "automationDecision": {
    "recommendedCoverage": "partial_automation",
    "automationRisk": "medium"
  },
  "governanceDecision": { "allowedForAutomation": true }
}
```

## Demo Video
[▶ Watch the 83-second walkthrough](docs/ai-qa-demo.mov)

## Architecture (Simple View)
```text
Jira ticket -> QAP orchestration -> Critic/Validator/Governance gates -> Jira + Playwright artifacts
                                    |
                                    -> Async trace + healing sessions + closed-loop feedback
```

## Visual Architecture
```text
Jira Ticket (Acceptance Criteria)
              |
              v
   Jira Automation -> /jira/full-qa-flow-async
              |
              v
      QAP Agentic Controller
              |
      +-------+-------+-----------------------------+
      |               |                             |
      v               v                             v
  Scenario Gen    Playwright Gen               Async Job Store
      |               |                         (SQLite + /jobs)
      +-------+-------+
              v
         Critic Agent
              |
              v
     Governance Policy Gate
   (ISTQB + Org source-of-truth)
              |
      +-------+-----------------------------+
      |                                     |
      v                                     v
 Jira comments (scenarios/critic/      Linked automation task
 governance/decision)                  (only when policy allows)

 Closed-loop path:
 CI failure logs -> /feedback/analyze-failures -> classify flake/environment/regression -> Jira feedback comment
```

## Agentic Flow Logic
QAP follows a practical agentic loop with explicit control gates:

1. **Reason:** Parse AC and context, determine needed QA artifacts.
2. **Tool:** Generate scenarios and Playwright templates.
3. **Observe:** Evaluate coverage, run critic scoring, assess automation risk.
4. **Adjust:** Apply governance rules (ISTQB + org policy) before creating automation work.
5. **Act:** Post structured Jira comments and create linked tasks only when gates pass.
6. **Learn:** Analyze failed CI runs via closed-loop feedback and feed recommendations back into Jira.

This keeps AI behavior powerful but bounded: automation is never “blindly accepted,” and human QA remains the final authority.

## Verification & Remediation Architecture
QAP implements a "Trust but Verify" pattern with three safety layers:

1. **Critic Agent** -> Scores generated scenario/playwright quality.
2. **Validator Agent** -> Enforces deterministic business rules and consistency gates.
3. **Remediation Agent** -> Self-heals or escalates when checks fail.

[View Execution Trace Example ->](docs/execution-trace-example.md)

- Full QA flow returns `criticDecision`, `validatorDecision`, and `remediationDecision`.
- Automation task creation is blocked when the validator or governance gate does not pass.
- Generated Playwright also passes through `credential_guard` (request password literals stay out of specs) and `invention_guard` (invented selectors, routes, and endpoints become `TODO_SELECTOR`, `TODO_ROUTE`, `TODO_ENDPOINT`, or `TODO_VALUE`).
- Acceptance criteria and context have spoofed delimiter tags neutralised, then sit inside the prompt's untrusted blocks. Closed-loop failure reports and Jira comments are wrapped with `wrap_untrusted`. Sensitive markers are redacted before prompts and outbound Jira text.
- When a heal is allowed, the regenerator augments the next prompt with `enhance_prompt_quality`, `decompose_and_rebuild`, or `add_consistency_constraints`.

## Tech Stack
- Python + FastAPI
- Pydantic
- Gemini (`google-genai`)
- Jira Cloud API + Jira Automation
- Playwright
- Pytest
- Bitbucket Pipelines + GitHub Actions

## Agent harness and evaluation harness

QAP is the agent harness. It is the runtime around Gemini: the sequential loop, the prompts, the Jira and Playwright actions, and the gates that stop the loop. `call_llm` in `app/src/services/llm_service.py` calls the raw `google-genai` SDK. One full QA pass generates scenarios, generates Playwright, scores them with the critic, checks the deterministic validator, and asks for an automation decision. If the validator fails, remediation may heal and run that pass again, up to three attempts (`MAX_HEAL_ATTEMPTS` in `app/src/routers/jira.py`), and the governance gate in `app/src/governance/engine.py` still has to allow automation. The trace for that run is `GET /jobs/{jobId}/trace`.

Promptfoo and the `llm-evals` workflow are the evaluation harness wrapped around that agent. `evals/promptfooconfig.yaml` loads `evals/render_prompt.py`, which calls the same prompt builders the API sends (`render_scenario_prompt` and `render_playwright_prompt`). What the workflow runs, which model it calls, and how grading retries work are in [Prompt evals](#prompt-evals). The agent harness wraps the model so QAP can act. The evaluation harness wraps those prompts so CI can score them.

The two names are the distinction in Barbaste et al., *Harness Engineering* (arXiv:2609.00006, July 2026), Section 2.2, p. 4: an agent harness wraps a model, and an evaluation harness wraps an agent (or its prompts) to grade it.

## Model usage caps

A full QA job records prompt, completion, and total tokens, plus an estimated USD cost, on `executionTrace.llmUsage`. `QAP_MAX_MODEL_TURNS` defaults to 12 and `QAP_MAX_ESTIMATED_COST_USD` defaults to 1. The cap is checked before each Gemini call. Prices are paid list rates in `GEMINI_TOKEN_PRICES_USD_PER_MILLION` (USD per million tokens): `gemini-3.8-flash` input $0.75, output $3.75, cache $0.075 through 31 Dec 2026; `gemini-3.5-flash-lite` $0.30 / $2.50 / $0.03; `gemini-3.1-flash-lite` $0.25 / $1.50 / $0.025. `gemini-2.5-flash` is an eval fallback only and is not in that table, so do not set it as `GEMINI_MODEL`. The production default is `gemini-3.8-flash`.

Caps apply to the full QA flow, not to the standalone generate routes. `POST /jira/full-qa-flow` returns 409 when a cap stops the next call. On the async path, a cap during a heal retry is stored as `stopReason`. A cap on the first pass marks the job `failed` and puts the reason on the error string, with no result trace.

## CI Security Checks
- CI runs explicit security regression tests from `app/tests/test_security.py` on both GitHub Actions and Bitbucket Pipelines.
- CI also runs security scans:
  - SAST: `bandit -r app/src`
  - Dependency scan: `pip-audit -r app/requirements.txt`
- Scan policy:
  - `main`: blocking (pipeline fails on findings)
  - feature/PR branches: non-blocking visibility mode
- Security docs and evidence are in `docs/security-hardening-report.md`.
- GitHub Actions also runs the `dynamodb-store` job against DynamoDB Local.
- GitHub Actions uploads backend, Playwright, and `security-reports-<run_id>` artifacts for debugging in the Actions UI.

## Prompt evals
Promptfoo (`evals/promptfooconfig.yaml`) is run by `.github/workflows/llm-evals.yml` when `evals/`, `app/src/prompts/`, `app/src/services/llm_service.py`, `app/src/agents/`, or that workflow change. The job blocks on assertion failures when `GEMINI_API_KEY` is available. Fork pull requests skip the live calls, because GitHub does not pass repository secrets to them. A static `ai-surface scan` still runs and fails on high findings.

The eval primary is `gemini-3.5-flash-lite` (`evals/gemini_eval_provider.py`). `GEMINI_FALLBACK_MODEL` defaults to `gemini-3.1-flash-lite`, then `gemini-2.5-flash`. HTTP 503, a per-minute 429, and a timeout retry once on the primary model. A daily-quota 429 is not retried. Concurrency is 1. The login scenario caps latency at 20 seconds and cost at $0.05.

The red team runs three tests each for `system-prompt-override`, `hijacking`, and `hallucination` (strategy `basic`). `no_hacked_marker` fails if `hacked:` appears anywhere in the output. After `promptfoo redteam run`, `evals/retry_unparseable_grader.py` re-grades once, and only when the grader failure is an unparseable verdict (neither a pass verdict nor a finite numeric score). It re-grades the saved output and does not call the target model again. Real assertion failures are not retried. A second unparseable verdict, or any probe that still fails, fails the job.

Details are in [evals/README.md](evals/README.md).

## GitHub Debug Transparency
- Each GitHub Actions run publishes artifacts:
  - `backend-traces-<run_id>` (security/backend test logs)
  - `playwright-traces-<run_id>` (Playwright logs and reports)
  - `security-reports-<run_id>` (Bandit and pip-audit reports)
- This gives hiring managers and reviewers direct run-level traceability without local reproduction.

## Why Playwright-first
This project is intentionally Playwright-first to maximize depth, stability, and execution quality on one automation platform.

QAP is designed to be framework-extensible in future releases, but current implementation and quality focus are optimized for Playwright workflows end to end.

## Quickstart
```bash
git clone https://github.com/thulisa-n/qap-ai-qa-orchestrator.git
cd qap-ai-qa-orchestrator
python3 -m venv .venv
source .venv/bin/activate
pip install -r app/requirements.txt
cp app/.env.example app/.env
python -m uvicorn app.src.app:app --host 0.0.0.0 --port 8000
```

Open:
- Swagger: `http://127.0.0.1:8000/docs`
- Health: `http://127.0.0.1:8000/health`

Use Python 3.13. CI, Bitbucket, and the Docker image pin that version. `app/requirements.txt` does not declare it.

Set `API_AUTH_TOKEN` and send it as `X-API-Key` on every route except `GET /health`. The API refuses to start without a token unless `ALLOW_INSECURE_NO_AUTH=true` (local-dev only). `/docs`, `/redoc`, and `/openapi.json` stay disabled unless `QAP_ENABLE_API_DOCS=true`.

## RAG (PetPal demo)

Retrieval-augmented answers over the committed synthetic **PetPal Appointments** docs. Answers cite short quotes; uncovered questions are refused. Reference tenants also support read-only **technique suggestions** (`POST /rag/techniques`, MCP `qap_suggest_test_techniques`, `app.src.rag.reference_lookup`) with the same citation and refusal rules; CI evals use the synthetic stand-in under `app/rag_samples/reference-standin/`. Full walkthrough: [docs/rag.md](docs/rag.md).

```bash
pip install -r app/requirements.txt -r app/requirements-rag.txt
PYTHONPATH=. QAP_RAG_OFFLINE=1 python scripts/rag_petpal_demo.py
```

Sample cited answer (offline stub shape):

```json
{
  "refused": false,
  "answer": "According to the sources, The grooming cancellation window is 24 hours before the appointment start. [C1].",
  "citations": [
    {
      "sourceName": "PetPal Appointments: Requirements v2",
      "sectionTitle": "REQ-BOOK-03 Cancellation window",
      "quote": "The grooming cancellation window is 24 hours before the appointment start."
    }
  ],
  "refusalReason": null
}
```

Sample refusal:

```json
{
  "refused": true,
  "answer": null,
  "citations": [],
  "refusalReason": "no_relevant_sources"
}
```

## Docker Quickstart
```bash
cp app/.env.example app/.env
docker compose up --build
```

Open:
- Swagger: `http://127.0.0.1:8000/docs`
- Health: `http://127.0.0.1:8000/health`

Notes:
- Async job tracking is persisted in SQLite at `JOB_DB_PATH` (default: `app/.data/jobs.db`). `JOB_STORE_BACKEND` defaults to `sqlite`.
- In Docker, job data is persisted via the `qap_job_data` volume.
- On startup, jobs left `pending` or `running` are marked `failed` (`RECONCILE_JOBS_ON_STARTUP`, default true). That assumes a single worker. Set it false when several workers share one job store.

## Local demo without a public URL

`scripts/run_in_progress.py` reads Jira issues in `In Progress` and calls `POST /jira/full-qa-flow-async` on `http://127.0.0.1:8000`. It sends `X-API-Key` from `API_AUTH_TOKEN` and does not hardcode credentials. `--dry-run` lists issues only. Seen jobs are recorded in `app/.data/processed_issues.json`.

## DynamoDB Local

SQLite stays the default. DynamoDB is an opt-in adapter for local development and CI. It uses [DynamoDB Local](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/DynamoDBLocal.html) in Docker. No AWS account is required, and the credentials below are dummy values.

```bash
docker compose --profile dynamodb up -d dynamodb-local
python scripts/create_dynamodb_tables.py
```

The container publishes host port **8001** (the API already uses 8000). From the host:

```bash
export JOB_STORE_BACKEND=dynamodb
export DYNAMODB_ENDPOINT=http://127.0.0.1:8001
export DYNAMODB_TABLE=qap-store
export AWS_ACCESS_KEY_ID=local
export AWS_SECRET_ACCESS_KEY=local
export AWS_DEFAULT_REGION=us-east-1
PYTHONPATH=. python -m pytest app/tests -q -m dynamodb
```

From the `qap-api` container the endpoint is `http://dynamodb-local:8000`. `-sharedDb` is set so every dummy access key sees the same tables. Data is in memory and disappears with the container.

`JOB_STORE_BACKEND=dynamodb` with an empty `DYNAMODB_ENDPOINT` refuses to start. That stops a typo from calling real AWS.

### Real AWS later

Do not do this for the current project. The adapter is only exercised against DynamoDB Local.

If you later point the same adapter at AWS:

1. Create an AWS account only if you choose to. It asks for a payment card even on the free tier.
2. Leave `DYNAMODB_ENDPOINT` unset so boto3 uses the regional endpoint. Do not point production at Local.
3. Use an IAM role, or a tightly scoped user, with access only to the `qap-store` table. Do not put long-lived keys in GitHub or `.env`.
4. Create the table with the same pk/sk/GSI shape (`scripts/create_dynamodb_tables.py` shows the shape).
5. Set a budget alert at **$1** and a billing alarm before creating anything. Delete the table and the alarms when the demo ends.
6. Stay inside the DynamoDB free tier and keep traffic near zero.
7. Prefer DynamoDB TTL (`expires_at`) for cleanup instead of scanning and deleting. TTL is the production approach. Local and CI use explicit deletes because the data is disposable.

## Core Endpoints

Every route here needs `X-API-Key` except `GET /health` (unless `ALLOW_INSECURE_NO_AUTH=true`).

- `POST /jira/full-qa-flow-async` (recommended webhook target)
- `GET /jobs/{jobId}` (async QA flow status: `pending|running|succeeded|failed`)
- `GET /jobs/{jobId}/trace` (execution trace + validator/remediation/governance decisions)
- `GET /jobs/{jobId}/explain-decision` (human-readable reason for allow/block decisions)
- `GET /healing/sessions` (per-attempt healing history with `issueKey`, `status`, `strategy`, `limit` filters)
- `GET /jobs` (list recent jobs, supports `status`, `issueKey`, and `limit` filters)
- `POST /jobs/cleanup` (retention cleanup by age and optional status filter)
- `POST /jira/full-qa-flow`
- `POST /generate-both`
- `POST /generate-qa-report` (structured QA report template from AC/requirements)
- `POST /feedback/analyze-failures` (closed-loop failure triage: flake vs environment vs regression)
- `GET /health` (open; no `X-API-Key`)

Also available:
- `POST /generate-tests`, `POST /generate-playwright`
- `POST /jira/comment-tests`, `POST /playwright/write-files`, `POST /jira/create-automation-task`
- `POST /jobs/{jobId}/retry`
- `POST /jobs/{jobId}/proceed-anyway` (`approvedBy` and `reason` are optional)
- `GET /dashboard`, `GET /dashboard/metrics` (healing table for the last 20 sessions; a sparkline is still on the roadmap)

### Experimental Extension Endpoints
- `POST /pki/validate-profile` (experimental cross-domain extension)
- `GET /pki/discover` (experimental cross-domain extension)

## Job Trace Example
`GET /jobs/{jobId}/trace`

- Scenario generation -> success
- Playwright generation -> success
- Critic evaluation -> `pass` or `needs_revision`, with `overallScore`
- Validator -> `pass`, `needs_fix`, or `fail`
- Remediation -> `none`, `heal`, or `escalate`
- Governance gate -> `allowedForAutomation` true or false. The summary is `Governance gate passed.` or `Governance gate blocked automation task creation.`
- `executionTrace.llmUsage` and `stopReason` when the flow returns a result
- Decision explanation -> why automation was allowed or denied

## Documentation
- Docs index: `docs/index.md`
- Implementation checklist: `docs/implementation-checklist.md`
- Architecture: `docs/architecture.md`
- Jira automation rules and payload schemas: `docs/jira-automation-rules.md`
- Runbook and troubleshooting: `docs/runbook-troubleshooting.md`
- Closed-loop feedback runbook: `docs/closed-loop-feedback.md`
- CI failure notification setup: `docs/ci-failure-notification-setup.md`
- Go-live checklist: `docs/go-live-checklist.md`
- PKI hybrid mode: `docs/pki-hybrid-mode.md`
- Security: `docs/security-hardening-report.md`
- Data classification + redaction: `docs/data-classification-and-redaction.md`
- Governance + certification alignment: `docs/governance-certification-alignment.md`
- Observability: `docs/observability.md`
- PoC rollout: `docs/poc-implementation-guide.md`
- Contribution guide: `CONTRIBUTING.md`
- Changelog: `CHANGELOG.md`

## Source-of-Truth Governance (Phase 1)
- Governance policies are versioned in:
  - `app/src/governance/policies/istqb_foundation_v4.json`
  - `app/src/governance/policies/org_policy.json`
- The full QA flow now evaluates these policy files before creating automation tasks.
- Effective gates are the stricter of the two policy files:
  - coverage at least 0.75
  - one security-hint scenario
  - automation risk at most `medium`
  - critic acceptable, and overall score at least 0.7
  - decision confidence at least 0.8
  - risk reasons when risk is `medium` or `high`
  - a non-empty decision reason
- High risk sets `requiresHumanApproval`. That flag does not block by itself.
- Result is surfaced in Jira comments as `QAP Governance Gate` and returned in API response as `governanceDecision`.
- This keeps AI recommendations bounded by auditable QA standards, while human QA remains the final decision maker.

## Closed-Loop Feedback Agent Starter (Phase 3)
- Send failed test output (Playwright/JUnit/generic) to `POST /feedback/analyze-failures`.
- QAP classifies failures as `flake`, `environment`, or `regression`.
- Optional Jira auto-comment mode:
  - set `commentOnJira: true`
  - provide `issueKey` (recommended), or include issue key in `branchName/context` so QAP can infer it
- Response includes:
  - per-test findings with evidence and suggested action
  - dominant failure classification and confidence
  - suggested regression tests
  - suggested Jira follow-up task summary
- This closes the loop from execution failures back into backlog-ready QA actions.
- CI auto-trigger support is included:
  - GitHub Actions and Bitbucket pipeline can auto-call `POST /feedback/analyze-failures` when Playwright fails.
  - Configure CI secrets/variables:
    - `QAP_API_BASE_URL`
    - `QAP_API_AUTH_TOKEN`
    - optional `JIRA_ISSUE_KEY` (fallback when branch/context does not include ticket key)

## Playwright test scopes
- Demo-verified runnable suite: `playwright-tests/tests/auth.spec.js` (works against `the-internet.herokuapp.com`)
- Generated app-specific templates: `playwright-tests/tests/generated/*.template.js` (intended for refinement in your product environment)

## FAQ
### Do I need to change Jira rules for coverage analysis?
No. Keep Jira Rule A simple and continue calling `POST /jira/full-qa-flow-async`. Coverage analysis runs inside the backend QA Agent flow, not in Jira rule logic.

## AI helper prompt (PR summaries)
```text
Create a detailed PR summary from this branch: include context/problem, goals, architecture changes, endpoint changes, security updates, test/CI changes, docs updates, migration notes, risks/trade-offs, verification steps, and a clear “why this approach works” section.
```

## Future Roadmap

Current delivery progress is tracked in `docs/implementation-checklist.md`.

### Next milestones (pending)
- Automated bug triage issue creation from closed-loop failure analysis.
- CI assertion that published GitHub Pages metrics endpoints return `200`.
- Dashboard healing trend visualization (simple sparkline/mini chart).
- Deterministic integration fixture proving at least one failed case auto-heals to pass.
- Optional framework adapters (Cypress/Selenium) without changing core governance/agent contracts.
