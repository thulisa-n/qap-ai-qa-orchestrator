"""Promptfoo provider for the Gemini eval gate.

Promptfoo 0.126 retries some HTTP 503s inside its own client, but the outages
on this gate came back as "No candidates" plus an error body, so they were not
retried. This provider calls Gemini itself:

- A 429 that is a daily quota block (RESOURCE_EXHAUSTED or a per-day quota id)
  is not retried on that model.
- HTTP 503, a per-minute 429, and a request timeout are retried once on the
  primary model, then the fallback chain is walked. A timeout on a fallback
  model moves to the next model, the same as a 503. Calls to one model stay
  far enough apart for that model's free-tier RPM (20s at 5 RPM, 6s at 15 RPM).
  Concurrency is 1.
- The default primary is gemini-3.5-flash-lite. GEMINI_MODEL or the provider
  config model overrides it. GEMINI_FALLBACK_MODEL is an ordered
  comma-separated chain. The default is gemini-3.1-flash-lite, then
  gemini-2.5-flash. Each is called once, and only after the previous model
  hit a daily-quota 429, a 503, or used up its retries. Set
  GEMINI_FALLBACK_MODEL to "none" to skip the chain.
  gemini-2.5-flash is listed on the models page and marked deprecated, with
  requests routing to gemini-3.5-flash-lite on 1 December 2026
  (https://ai.google.dev/gemini-api/docs/models, checked 2026-11-30).
- HTTP 400, 401, and 403 fail on the first response. A normal response is
  returned immediately so Promptfoo assertions are not retried.

Provider config maxRetries is 0 so Promptfoo does not run this loop again.
"""

from __future__ import annotations

import json
import os
import random
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

PRIMARY_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS = (
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
)
MAX_ATTEMPTS = 2
# Seconds between starts for one model. 20s is 3/minute on a 5 RPM model.
# 6s is 10/minute on a 15 RPM model. Unknown models use the 5 RPM gap.
MODEL_INTERVAL_SECONDS = {
    "gemini-3.8-flash": 20,
    "gemini-3.6-flash": 20,
    "gemini-2.5-flash": 20,
    "gemini-4-hydrogen": 20,
    "gemini-3.5-flash-lite": 6,
    "gemini-3.1-flash-lite": 6,
}
DEFAULT_INTERVAL_SECONDS = 20
_MODEL_SLOTS: dict[str, float] = {}
_MODEL_SLOT_LOCK = threading.Lock()
# Promptfoo 0.126 kills the Python worker after REQUEST_TIMEOUT_MS (default
# 300s) for the whole call_api, including retries. Each socket stays open long
# enough for a loaded generateContent, and the waits plus those sockets stay
# under that limit.
PROMPTFOO_REQUEST_TIMEOUT_SECONDS = 300
OVERALL_BUDGET_SECONDS = 240
PER_CALL_TIMEOUT_SECONDS = 60
MIN_CALL_SECONDS = 5
BACKOFF_BASE_SECONDS = 10
# Paid list prices in USD per 1,000,000 tokens, used only so Promptfoo's cost
# assertion can see an estimate. Source: https://ai.google.dev/gemini-api/docs/pricing
# checked 2026-11-30. Introductory paid rates through 2026-12-31.
TOKEN_PRICES_USD_PER_MILLION = {
    "gemini-3.8-flash": {"input": 0.75, "output": 3.75},
    "gemini-3.6-flash": {"input": 0.75, "output": 3.75},
    # Standard prices. Source: https://ai.google.dev/gemini-api/docs/pricing
    # checked 2026-11-30. Output prices include thinking tokens.
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
    "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50},
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50},
}
HARD_STATUSES = frozenset({400, 401, 403})
RETRY_STATUSES = frozenset({429, 503})
GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiCall:
    """One Gemini HTTP result. A plain class so Promptfoo can import this file.

    Promptfoo loads the provider with importlib and does not insert the module
    into sys.modules first. A dataclass looks that entry up and crashes.
    """

    def __init__(self, status: int | None, body: dict | None, timed_out: bool = False) -> None:
        self.status = status
        self.body = body
        self.timed_out = timed_out


def interval_seconds(model: str) -> float:
    """Gap between calls to one model, under that model's free-tier RPM."""
    return MODEL_INTERVAL_SECONDS.get(model, DEFAULT_INTERVAL_SECONDS)


def fallback_models_from_env(raw: str | None = None) -> list[str]:
    """Return the fallback chain. An empty list means fallback is off."""
    if raw is None:
        raw = os.environ.get("GEMINI_FALLBACK_MODEL")
    if raw is None:
        return list(DEFAULT_FALLBACK_MODELS)
    cleaned = raw.strip()
    if cleaned.lower() in {"", "none", "off", "disabled"}:
        return []
    models: list[str] = []
    for part in cleaned.split(","):
        name = part.strip()
        if name and name.lower() not in {"none", "off", "disabled"}:
            models.append(name)
    return models


def backoff_seconds(failure_index: int, rng: Callable[[], float] = random.random) -> float:
    """Wait before the next attempt. failure_index 0 is the first gap."""
    base = BACKOFF_BASE_SECONDS * (2**failure_index)
    return base * (0.75 + 0.5 * rng())


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float | None:
    prices = TOKEN_PRICES_USD_PER_MILLION.get(model)
    if prices is None:
        return None
    return (
        max(prompt_tokens, 0) * prices["input"] + max(completion_tokens, 0) * prices["output"]
    ) / 1_000_000


def _error_status(http_status: int, body: dict | None) -> int:
    code = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), int):
            code = error["code"]
    if http_status >= 400:
        return http_status
    if code is not None:
        return code
    return http_status


def _output_text(body: dict | None) -> str | None:
    if not isinstance(body, dict):
        return None
    candidates = body.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        return None
    parts = (candidates[0].get("content") or {}).get("parts") or []
    texts = [part.get("text", "") for part in parts if isinstance(part, dict) and part.get("text")]
    if not texts:
        return None
    return "".join(texts)


def _usage(body: dict | None) -> tuple[int, int, int]:
    meta = body.get("usageMetadata") if isinstance(body, dict) else None
    if not isinstance(meta, dict):
        return 0, 0, 0
    prompt_tokens = int(meta.get("promptTokenCount") or 0)
    completion_tokens = int(meta.get("candidatesTokenCount") or 0) + int(
        meta.get("thoughtsTokenCount") or 0
    )
    total_tokens = int(meta.get("totalTokenCount") or (prompt_tokens + completion_tokens))
    return prompt_tokens, completion_tokens, total_tokens


def _prompt_text(prompt: object) -> str:
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list):
        chunks: list[str] = []
        for item in prompt:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict):
                content = item.get("content") or item.get("text") or ""
                if isinstance(content, str):
                    chunks.append(content)
        return "\n".join(chunks)
    return str(prompt)


def _record_fallback(line: str) -> None:
    print(line, file=sys.stderr)
    path = os.environ.get("QAP_EVAL_FALLBACK_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def default_transport(
    model: str,
    prompt: str,
    api_key: str,
    timeout_s: float,
    temperature: float,
    max_output_tokens: int,
) -> GeminiCall:
    url = GENERATE_URL.format(model=urllib.parse.quote(model, safe=""))
    payload = json.dumps(
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_output_tokens,
            },
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            raw = response.read().decode("utf-8")
            body = json.loads(raw) if raw else {}
            return GeminiCall(status=int(response.status), body=body if isinstance(body, dict) else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"error": {"code": int(exc.code), "message": raw[:300]}}
        return GeminiCall(status=int(exc.code), body=parsed if isinstance(parsed, dict) else {})
    except (TimeoutError, socket.timeout):
        return GeminiCall(status=None, body=None, timed_out=True)
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            return GeminiCall(status=None, body=None, timed_out=True)
        return GeminiCall(status=0, body={"error": {"message": "connection failed"}})


def _success(
    model: str,
    body: dict,
    *,
    fallback_used: bool,
    attempts: int,
    latency_ms: int,
) -> dict:
    prompt_tokens, completion_tokens, total_tokens = _usage(body)
    cost = estimate_cost_usd(model, prompt_tokens, completion_tokens)
    result = {
        "output": _output_text(body) or "",
        # Promptfoo 0.126 uses this instead of the wall clock around call_api,
        # so backoff and failed attempts are not the latency assertion.
        "latencyMs": latency_ms,
        "tokenUsage": {
            "prompt": prompt_tokens,
            "completion": completion_tokens,
            "total": total_tokens,
        },
        "metadata": {
            "model": model,
            "fallbackUsed": fallback_used,
            "attempts": attempts,
        },
    }
    if cost is not None:
        result["cost"] = cost
    return result


def _failure(message: str, *, model: str, attempts: int, fallback_used: bool) -> dict:
    return {
        "error": message,
        "metadata": {
            "model": model,
            "fallbackUsed": fallback_used,
            "attempts": attempts,
        },
    }


def _is_daily_quota(call: GeminiCall) -> bool:
    """True when a 429 is the daily free-tier cap, not a per-minute limit."""
    if call.timed_out:
        return False
    if _error_status(call.status or 0, call.body) != 429:
        return False
    blob = json.dumps(call.body or {}).lower()
    if any(token in blob for token in ("perminute", "per_minute", "per minute", "retryinfo", "retrydelay")):
        return False
    if any(token in blob for token in ("perday", "per_day", "per day", "requests per day", "daily")):
        return True
    error = call.body.get("error") if isinstance(call.body, dict) else None
    return isinstance(error, dict) and str(error.get("status", "")).upper() == "RESOURCE_EXHAUSTED"


def _pace_model(
    model: str,
    *,
    now: Callable[[], float],
    sleep: Callable[[float], None],
    interval_s: float | None,
) -> None:
    gap = interval_seconds(model) if interval_s is None else interval_s
    if gap <= 0:
        return
    interval_s = gap
    with _MODEL_SLOT_LOCK:
        previous = _MODEL_SLOTS.get(model)
        current = now()
        wait = 0.0 if previous is None else interval_s - (current - previous)
        if wait < 0:
            wait = 0.0
        _MODEL_SLOTS[model] = current + wait
    if wait > 0:
        sleep(wait)


def _classify(call: GeminiCall) -> str:
    if call.timed_out:
        return "timeout"
    status = _error_status(call.status or 0, call.body)
    if status in HARD_STATUSES:
        return "hard"
    if status in RETRY_STATUSES:
        return "retry"
    if _output_text(call.body):
        return "ok"
    return "other"


def complete(
    prompt: object,
    *,
    primary_model: str,
    fallback_models: list[str] | None,
    api_key: str,
    temperature: float,
    max_output_tokens: int,
    transport: Callable[..., GeminiCall] = default_transport,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
    now: Callable[[], float] = time.monotonic,
    attempts: int = MAX_ATTEMPTS,
    timeout_s: float = PER_CALL_TIMEOUT_SECONDS,
    budget_s: float = OVERALL_BUDGET_SECONDS,
    model_interval_s: float | None = None,
) -> dict:
    text = _prompt_text(prompt)
    if not api_key:
        return _failure(
            "GEMINI_API_KEY is not set.",
            model=primary_model,
            attempts=0,
            fallback_used=False,
        )

    origin = now()

    def remaining() -> float:
        return budget_s - (now() - origin)

    last_retry_status: int | None = None
    last_was_timeout = False

    def invoke(model: str) -> tuple[GeminiCall, int] | None:
        left = remaining()
        if left < MIN_CALL_SECONDS:
            return None
        this_timeout = min(float(timeout_s), left)
        _pace_model(model, now=now, sleep=sleep, interval_s=model_interval_s)
        started = time.perf_counter()
        call = transport(
            model,
            text,
            api_key,
            this_timeout,
            temperature,
            max_output_tokens,
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return call, elapsed_ms

    for index in range(attempts):
        if index:
            left = remaining()
            if left < MIN_CALL_SECONDS:
                break
            sleep(min(backoff_seconds(index - 1, rng), left - MIN_CALL_SECONDS))
        invoked = invoke(primary_model)
        if invoked is None:
            break
        call, latency_ms = invoked
        kind = _classify(call)
        if kind == "ok":
            _record_fallback(f"Model {primary_model} produced the graded output.")
            return _success(
                primary_model,
                call.body or {},
                fallback_used=False,
                attempts=index + 1,
                latency_ms=latency_ms,
            )
        if kind == "hard":
            status = _error_status(call.status or 0, call.body)
            return _failure(
                f"Gemini rejected the prompt with HTTP {status}. Not retried.",
                model=primary_model,
                attempts=index + 1,
                fallback_used=False,
            )
        if kind == "retry":
            last_retry_status = _error_status(call.status or 0, call.body)
            last_was_timeout = False
            if _is_daily_quota(call):
                break
            continue
        if kind == "timeout":
            last_was_timeout = True
            last_retry_status = None
            continue
        return _failure(
            "Gemini returned a response that cannot be graded. Not retried.",
            model=primary_model,
            attempts=index + 1,
            fallback_used=False,
        )

    chain = [
        model
        for model in (fallback_models or [])
        if model and model != primary_model
    ]
    # A timeout uses the same chain as a 503 or a daily-quota 429.
    enter_chain = bool(chain) and (last_was_timeout or last_retry_status in RETRY_STATUSES)
    if enter_chain:
        previous = primary_model
        previous_status = last_retry_status
        previous_timed_out = last_was_timeout
        for offset, model in enumerate(chain):
            invoked = invoke(model)
            if invoked is None:
                return _failure(
                    f"Gemini stayed unavailable (HTTP {previous_status}) and the "
                    "retry budget was used up before the next fallback call.",
                    model=previous,
                    attempts=attempts + offset,
                    fallback_used=offset > 0,
                )
            call, latency_ms = invoked
            kind = _classify(call)
            if kind == "ok":
                if previous_timed_out:
                    after = f"{previous} timed out"
                else:
                    after = f"{previous} returned HTTP {previous_status}"
                _record_fallback(
                    f"Model {model} produced the graded output after {after}."
                )
                return _success(
                    model,
                    call.body or {},
                    fallback_used=True,
                    attempts=attempts + offset + 1,
                    latency_ms=latency_ms,
                )
            if kind == "hard":
                status = _error_status(call.status or 0, call.body)
                return _failure(
                    f"Gemini rejected the prompt with HTTP {status}. Not retried.",
                    model=model,
                    attempts=attempts + offset + 1,
                    fallback_used=True,
                )
            if kind not in {"retry", "timeout"}:
                return _failure(
                    "Gemini returned a response that cannot be graded. Not retried.",
                    model=model,
                    attempts=attempts + offset + 1,
                    fallback_used=True,
                )
            status = None if call.timed_out else _error_status(call.status or 0, call.body)
            detail = "timed out" if call.timed_out else f"HTTP {status}"
            if previous_timed_out:
                prior = f"{previous} timed out"
            else:
                prior = f"{previous} returned HTTP {previous_status}"
            _record_fallback(
                f"Fallback model {model} was called once after {prior} and {detail}."
            )
            move_on = kind == "timeout" or (
                kind == "retry" and status in {503, 429}
            )
            if not move_on:
                return _failure(
                    f"Fallback model {model} was called once and {detail}.",
                    model=model,
                    attempts=attempts + offset + 1,
                    fallback_used=True,
                )
            previous = model
            previous_timed_out = kind == "timeout"
            previous_status = status or previous_status
        tail = "timed out" if previous_timed_out else f"HTTP {previous_status}"
        return _failure(
            f"Fallback model {previous} was called once and {tail}.",
            model=previous,
            attempts=attempts + len(chain),
            fallback_used=True,
        )

    if last_was_timeout:
        return _failure(
            f"Gemini timed out on all {attempts} attempts. No fallback call.",
            model=primary_model,
            attempts=attempts,
            fallback_used=False,
        )
    return _failure(
        f"Gemini stayed unavailable (HTTP {last_retry_status}) after {attempts} attempts.",
        model=primary_model,
        attempts=attempts,
        fallback_used=False,
    )


def call_api(prompt: object, options: dict | None = None, context: dict | None = None) -> dict:
    del context
    config = (options or {}).get("config") or {}
    primary = str(config.get("model") or os.environ.get("GEMINI_MODEL") or PRIMARY_MODEL)
    configured_fallback = config.get("fallbackModel")
    fallback_models = (
        fallback_models_from_env(str(configured_fallback))
        if configured_fallback is not None
        else fallback_models_from_env()
    )
    temperature = float(config.get("temperature", 0.2))
    max_output_tokens = int(config.get("maxOutputTokens", 4096))
    return complete(
        prompt,
        primary_model=primary,
        fallback_models=fallback_models,
        api_key=os.environ.get("GEMINI_API_KEY", ""),
        temperature=temperature,
        max_output_tokens=max_output_tokens,
        transport=default_transport,
    )
