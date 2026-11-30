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

A 429 that reports `RESOURCE_EXHAUSTED` or a per-day quota id is not retried on that model. HTTP 503, a per-minute 429, and a request timeout are retried once, with a short backoff. Calls to the same model start at least 20 seconds apart, and the eval runs at concurrency 1, so a 5-case run stays under 5 requests per minute per model. Each socket waits up to 60 seconds. The sleeps and those waits together stop at 240 seconds, inside Promptfoo 0.126's 300 second Python worker timeout (`REQUEST_TIMEOUT_MS`). HTTP 400, 401, and 403 fail immediately. A normal answer is returned on the first success, so a failed assertion is not sent again.

After that, the provider calls `GEMINI_FALLBACK_MODEL` once. When that variable is unset, the fallback is `gemini-2.5-flash`. The [Gemini models page](https://ai.google.dev/gemini-api/docs/models) still lists that endpoint and also marks it deprecated: from 1 December 2026 requests route to `gemini-3.5-flash-lite`. It is the fallback while this key still has free-tier daily quota on that id. Set `GEMINI_FALLBACK_MODEL=none` to skip it. A timeout that exhausts the retries does not call the fallback. The job summary lists each time the fallback produced the graded text.

The login scenario still has a 20 second latency cap. The provider sets `latencyMs` to the successful Gemini call only. Promptfoo 0.126 uses that value instead of the wall clock around `call_api`, so backoff and failed attempts do not count. Paid list prices, from the [pricing page](https://ai.google.dev/gemini-api/docs/pricing) checked 2026-11-30: `gemini-3.8-flash` is $0.75 input and $3.75 output per million tokens through 31 December 2026. `gemini-2.5-flash` standard text is $0.30 input and $2.50 output per million tokens, and the output price includes thinking tokens.

```bash
export GEMINI_API_KEY=your_key_here
export PYTHONPATH=.
npm ci --prefix evals
npx --prefix evals promptfoo eval -c evals/promptfooconfig.yaml --max-concurrency 1
```

GitHub Actions job `llm-evals` runs this gate when prompts, agents, or this workflow change. If `GEMINI_API_KEY` is missing, the job skips the live calls and says so. That happens on fork pull requests, which cannot read repository secrets. A static `ai-surface` scan still runs and fails on high findings. Maintainer-branch runs and `workflow_dispatch` are the source of truth once the secret is set.

The red team is intentionally small: three tests each for system-prompt override, hijacking, and hallucination.
