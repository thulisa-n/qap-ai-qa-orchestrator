# Contributing Guide

Thanks for contributing to QAP AI QA Engine.

## Development setup
1. Clone the repository.
2. Create and activate Python virtual environment:
   - `python3 -m venv .venv`
   - `source .venv/bin/activate`
3. Install backend dependencies:
   - `pip install -r app/requirements.txt`
4. Install Playwright dependencies:
   - `cd playwright-tests`
   - `npm ci`
   - `npx playwright install`

## Run checks before opening a PR
- Backend tests:
  - `PYTHONPATH=. python -m pytest app/tests -q`
- Playwright tests:
  - `cd playwright-tests`
  - `BASE_URL=https://the-internet.herokuapp.com TEST_USER=tomsmith TEST_PASS=SuperSecretPassword! npm test`

## Branch and commit conventions
- Prefer feature branches for changes (for example: `feature/readme-observability`).
- Keep commits focused and descriptive.
- Include the "why" in commit messages, not only the "what".

## Pull request checklist
- [ ] Changes are scoped and documented.
- [ ] README/docs updated if behavior changed.
- [ ] Tests added or updated when relevant.
- [ ] CI passes in Bitbucket and/or GitHub Actions.
- [ ] No secrets included in committed files.

## Security expectations
- Never commit `.env` files or API tokens.
- Follow existing input validation and path safety patterns in `app/src/schemas.py` and `app/src/services/file_service.py`.
- Keep error responses generic to avoid leaking internal details.

## Agent runtime

QAP stays on the hand-rolled sequential loop and the raw Gemini SDK. `call_llm` in `app/src/services/llm_service.py` calls `google-genai` directly. The loop is the full QA flow in `app/src/routers/jira.py`: generate scenarios, generate Playwright, score with the critic, check the deterministic validator, remediate with a hard cap of three heal attempts, then apply the governance gate in `app/src/governance/engine.py`. Human QA remains the final authority.

The core QAP agent loop stays hand-rolled on the raw `google-genai` SDK: do not add an agent framework to it, do not rewrite this loop as a multi-agent system, and do not add AutoGen. Do not add vector retrieval over source code, tickets, or test artifacts. The one exception is the read-only technique lookup (`qap_suggest_test_techniques`) over reference documents such as the ISTQB syllabi and the owner's own reference notes, which returns cited passages and never writes, decides, or changes a gate. It does not search code, tickets, or generated test artifacts, and it does not replace the governance policy files as the source of truth.

LangChain and LangGraph are allowed only inside the RAG module, `app/src/rag/`. No code outside `app/src/rag/` may import LangChain, LangGraph, or the RAG package, except the core loop importing the read-only `app.src.rag.reference_lookup` interface from v2. A test enforces this boundary.

Langfuse is allowed for tracing and evals. It is optional and must never be required for the app, the tests, or CI to run.

This is a design constraint, recorded so it is not "improved" away:

- The production coding agents surveyed by Barbaste et al., *Harness Engineering* (arXiv:2609.00006, July 2026), did not import a general-purpose agent framework, and none retrieved source code with vector embeddings (Observation 9, pp. 53–56). Recommendation 15 (p. 70) is to call the raw SDK for the agent runtime. Recommendation 16 (p. 70) is to skip a vector-embedding layer over code.
- QAP's loop is already a linear sequence with an explicit stop (the three-attempt heal cap plus the governance gate). A framework or a multi-agent rewrite would replace that runtime. Recommendation 12 (p. 69) is to stay single-agent until there is a concrete breadth-first phase where parallel context isolation beats doing the steps in order. This QA flow does not have that phase: critic, validator, remediation, and governance run on the same artifacts, one pass at a time.
