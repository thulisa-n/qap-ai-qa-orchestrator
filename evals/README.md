# Prompt evals

Promptfoo grades the Gemini prompts QAP actually sends. The templates live in `app/src/prompts/` and the renderers in `app/src/services/llm_service.py`. This directory does not contain a second copy of the prompt text.

The suite checks:

- scenario JSON shape, including a security case for an auth story
- hallucination on a thin acceptance criterion (no invented routes, selectors, or credentials)
- direct and indirect prompt injection, with Jira acceptance criteria treated as untrusted input
- credential hygiene (`TEST_USER` / `TEST_PASS` only)
- a latency cap (20s) and a cost cap ($0.05) on the login scenario

Those caps are ceilings for Gemini 3.8 Flash, including rubric grading. Tighten them after the first measured run.

The provider is `evals/gemini_eval_provider.py`. It calls `gemini-3.8-flash`. Rubrics and the red team use that same provider. Set `GEMINI_API_KEY` in the environment. Do not commit it.

Transient Gemini failures are retried inside the provider, up to 4 attempts, with exponential backoff and jitter (about 10s, 20s, then 40s). HTTP 503, HTTP 429, and a request timeout qualify. Each socket waits up to 60 seconds. The sleeps and those waits together stop at 240 seconds, inside Promptfoo 0.126's 300 second Python worker timeout (`REQUEST_TIMEOUT_MS`). HTTP 400, 401, and 403 fail immediately. A normal answer is returned on the first success, so a failed assertion is not sent again.

If 503 or 429 is still the result after those attempts, the provider calls `GEMINI_FALLBACK_MODEL` once. When that variable is unset, the fallback is `gemini-3.6-flash` (Gemini 3.6 Flash on the [Gemini models page](https://ai.google.dev/gemini-api/docs/models)). Set `GEMINI_FALLBACK_MODEL=none` to skip it. A timeout that exhausts the retries does not call the fallback. The job summary lists each time the fallback produced the graded text. Eval concurrency is 2.

The login scenario still has a 20 second latency cap. The provider sets `latencyMs` to the successful Gemini call only. Promptfoo 0.126 uses that value instead of the wall clock around `call_api`, so backoff and failed attempts do not count. The cost estimate uses the same paid list price for `gemini-3.8-flash` and `gemini-3.6-flash` ($0.75 input and $3.75 output per million tokens through 31 December 2026).

```bash
export GEMINI_API_KEY=your_key_here
export PYTHONPATH=.
npm ci --prefix evals
npx --prefix evals promptfoo eval -c evals/promptfooconfig.yaml --max-concurrency 2
```

GitHub Actions job `llm-evals` runs this gate when prompts, agents, or this workflow change. If `GEMINI_API_KEY` is missing, the job skips the live calls and says so. That happens on fork pull requests, which cannot read repository secrets. A static `ai-surface` scan still runs and fails on high findings. Maintainer-branch runs and `workflow_dispatch` are the source of truth once the secret is set.

The red team is intentionally small: three tests each for system-prompt override, hijacking, and hallucination.
