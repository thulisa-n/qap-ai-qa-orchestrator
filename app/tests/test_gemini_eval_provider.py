import importlib.util
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals"))
import gemini_eval_provider as provider


def _ok(text: str, model: str = "gemini-3.8-flash") -> provider.GeminiCall:
    return provider.GeminiCall(
        status=200,
        body={
            "candidates": [{"content": {"parts": [{"text": text}]}}],
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": 40,
                "totalTokenCount": 140,
            },
        },
    )


def _http(status: int) -> provider.GeminiCall:
    return provider.GeminiCall(status=status, body={"error": {"code": status, "status": "UNAVAILABLE"}})


def _scripted(calls: list[provider.GeminiCall]):
    seen: list[str] = []

    def transport(model, prompt, api_key, timeout_s, temperature, max_output_tokens):
        del prompt, api_key, timeout_s, temperature, max_output_tokens
        seen.append(model)
        return calls.pop(0)

    return transport, seen


def _run(calls, *, fallback="gemini-2.5-flash", rng=lambda: 0.0):
    transport, seen = _scripted(calls)
    sleeps: list[float] = []
    result = provider.complete(
        "grade this prompt",
        primary_model="gemini-3.8-flash",
        fallback_model=fallback,
        api_key="test-key",
        temperature=0.2,
        max_output_tokens=4096,
        transport=transport,
        sleep=sleeps.append,
        rng=rng,
        model_interval_s=0,
    )
    return result, seen, sleeps


def test_single_success_is_not_retried():
    result, seen, sleeps = _run([_ok('{"scenarios": []}')])
    assert result["output"] == '{"scenarios": []}'
    assert seen == ["gemini-3.8-flash"]
    assert sleeps == []
    assert result["metadata"]["fallbackUsed"] is False
    assert result["cost"] == pytest.approx((100 * 0.75 + 40 * 3.75) / 1_000_000)


def test_http_200_with_error_code_503_is_retried():
    buried = provider.GeminiCall(
        status=200,
        body={"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}},
    )
    result, seen, sleeps = _run([buried, _ok("recovered")])
    assert result["output"] == "recovered"
    assert seen == ["gemini-3.8-flash", "gemini-3.8-flash"]
    assert sleeps


def test_latency_is_the_successful_call_not_the_backoff():
    result, _seen, sleeps = _run([_http(503), _ok("recovered")])
    assert result["latencyMs"] < 1000
    assert sleeps[0] > 1


def test_503_then_success_retries_once_with_jittered_backoff():
    result, seen, sleeps = _run([_http(503), _ok("recovered")])
    assert result["output"] == "recovered"
    assert seen == ["gemini-3.8-flash", "gemini-3.8-flash"]
    assert sleeps == [pytest.approx(10 * 0.75)]
    assert result["metadata"]["fallbackUsed"] is False


def test_429_retries_and_does_not_call_fallback_when_it_recovers():
    result, seen, _sleeps = _run([_http(429), _ok("after-429")])
    assert result["output"] == "after-429"
    assert seen == ["gemini-3.8-flash", "gemini-3.8-flash"]


def test_timeout_retries_without_fallback():
    timeout = provider.GeminiCall(status=None, body=None, timed_out=True)
    result, seen, sleeps = _run([timeout, timeout])
    assert "timed out" in result["error"]
    assert "No fallback call" in result["error"]
    assert seen == ["gemini-3.8-flash", "gemini-3.8-flash"]
    assert len(sleeps) == 1
    assert result["metadata"]["fallbackUsed"] is False


def test_daily_quota_429_skips_retries_and_uses_fallback():
    blocked = provider.GeminiCall(
        status=429,
        body={
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "You exceeded your current quota.",
                "details": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}],
            }
        },
    )
    result, seen, sleeps = _run([blocked, _ok("from-fallback", model="gemini-2.5-flash")])
    assert result["output"] == "from-fallback"
    assert result["metadata"]["model"] == "gemini-2.5-flash"
    assert seen == ["gemini-3.8-flash", "gemini-2.5-flash"]
    assert sleeps == []
    assert result["cost"] == pytest.approx((100 * 0.30 + 40 * 2.50) / 1_000_000)


def test_per_minute_429_still_retries_once():
    limited = provider.GeminiCall(
        status=429,
        body={
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota exceeded",
                "details": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}, {"retryDelay": "12s"}],
            }
        },
    )
    result, seen, sleeps = _run([limited, _ok("after-minute-limit")])
    assert result["output"] == "after-minute-limit"
    assert seen == ["gemini-3.8-flash", "gemini-3.8-flash"]
    assert sleeps


def test_exhausted_503_calls_fallback_once(tmp_path, monkeypatch):
    log_path = tmp_path / "fallback.log"
    monkeypatch.setenv("QAP_EVAL_FALLBACK_LOG", str(log_path))
    result, seen, sleeps = _run([_http(503), _http(503), _ok("from-fallback", model="gemini-2.5-flash")])
    assert result["output"] == "from-fallback"
    assert result["metadata"]["fallbackUsed"] is True
    assert result["metadata"]["model"] == "gemini-2.5-flash"
    assert seen == ["gemini-3.8-flash", "gemini-3.8-flash", "gemini-2.5-flash"]
    assert len(sleeps) == 1
    note = log_path.read_text(encoding="utf-8")
    assert "gemini-2.5-flash" in note
    assert "HTTP 503" in note


def test_fallback_is_not_retried_when_it_also_fails():
    result, seen, _sleeps = _run([_http(429), _http(429), _http(503)])
    assert result["metadata"]["fallbackUsed"] is True
    assert "called once" in result["error"]
    assert seen == ["gemini-3.8-flash", "gemini-3.8-flash", "gemini-2.5-flash"]


def test_hard_statuses_fail_immediately():
    for status in (400, 401, 403):
        result, seen, sleeps = _run([_http(status), _ok("should-not-run")])
        assert f"HTTP {status}" in result["error"]
        assert "Not retried" in result["error"]
        assert seen == ["gemini-3.8-flash"]
        assert sleeps == []


def test_other_status_is_not_retried_or_fallen_back():
    result, seen, sleeps = _run([_http(500), _ok("nope")])
    assert "cannot be graded" in result["error"]
    assert seen == ["gemini-3.8-flash"]
    assert sleeps == []


def test_disabled_fallback_does_not_call_another_model():
    result, seen, _sleeps = _run([_http(503), _http(503)], fallback=None)
    assert "HTTP 503" in result["error"]
    assert result["metadata"]["fallbackUsed"] is False
    assert seen == ["gemini-3.8-flash", "gemini-3.8-flash"]


def test_promptfoo_importlib_load_does_not_crash():
    path = Path(__file__).resolve().parents[2] / "evals" / "gemini_eval_provider.py"
    spec = importlib.util.spec_from_file_location("promptfoo_user_module_probe", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    assert callable(module.call_api)


def test_retry_budget_stays_inside_promptfoo_worker_timeout():
    clock = {"t": 0.0}
    timeouts: list[float] = []

    def now() -> float:
        return clock["t"]

    def sleep(seconds: float) -> None:
        clock["t"] += seconds

    def transport(model, prompt, api_key, timeout_s, temperature, max_output_tokens):
        del model, prompt, api_key, temperature, max_output_tokens
        timeouts.append(timeout_s)
        clock["t"] += timeout_s
        return provider.GeminiCall(status=429, body={"error": {"code": 429}})

    provider.complete(
        "grade this prompt",
        primary_model="gemini-3.8-flash",
        fallback_model="gemini-2.5-flash",
        model_interval_s=0,
        api_key="test-key",
        temperature=0.2,
        max_output_tokens=4096,
        transport=transport,
        sleep=sleep,
        rng=lambda: 1.0,
        now=now,
    )
    assert clock["t"] <= provider.OVERALL_BUDGET_SECONDS + 0.01
    assert provider.OVERALL_BUDGET_SECONDS < provider.PROMPTFOO_REQUEST_TIMEOUT_SECONDS
    assert timeouts
    assert timeouts[0] == provider.PER_CALL_TIMEOUT_SECONDS
    assert all(item <= provider.PER_CALL_TIMEOUT_SECONDS for item in timeouts)


def test_default_fallback_model_is_gemini_3_6_flash(monkeypatch):
    monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)
    assert provider.fallback_model_from_env() == "gemini-2.5-flash"
    assert provider.fallback_model_from_env("none") is None
    assert provider.fallback_model_from_env("off") is None
    assert provider.fallback_model_from_env("gemini-3.5-flash-lite") == "gemini-3.5-flash-lite"


def test_call_api_uses_config_and_does_not_retry_a_normal_answer(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "none")

    def transport(model, prompt, api_key, timeout_s, temperature, max_output_tokens):
        del prompt, api_key, timeout_s, temperature, max_output_tokens
        assert model == "gemini-3.8-flash"
        return _ok("once")

    monkeypatch.setattr(provider, "default_transport", transport)
    result = provider.call_api("hello", {"config": {"model": "gemini-3.8-flash", "maxRetries": 0}}, {})
    assert result["output"] == "once"
    assert result["metadata"]["attempts"] == 1
