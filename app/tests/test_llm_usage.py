import pytest
from fastapi.testclient import TestClient

from app.src.app import app
from app.src.settings import get_settings
from app.src.services.llm_service import (
    LlmCapExceeded,
    begin_job_llm_budget,
    call_llm,
    end_job_llm_budget,
    estimate_gemini_cost_usd,
    last_llm_usage,
    usage_from_response,
)
from app.tests.test_api_smoke import (
    VALID_ARTIFACT_CRITIC_NEEDS_FIX_JSON,
    VALID_AUTOMATION_DECISION_YES_JSON,
    VALID_PLAYWRIGHT_JSON,
    VALID_TESTS_JSON,
)


class _Usage:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class _Response:
    def __init__(self, text: str, usage: _Usage | None):
        self.text = text
        self.usage_metadata = usage


class _Models:
    def __init__(self, texts: list[str], usage: _Usage):
        self.texts = texts
        self.usage = usage
        self.calls = 0

    def generate_content(self, **_kwargs):
        self.calls += 1
        text = self.texts[self.calls - 1] if self.calls <= len(self.texts) else "{}"
        return _Response(text, self.usage)


class _Client:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.models = _MODELS


_MODELS = _Models(texts=['{"ok": true}'], usage=_Usage())


@pytest.fixture
def gemini_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("QAP_MAX_MODEL_TURNS", "12")
    monkeypatch.setenv("QAP_MAX_ESTIMATED_COST_USD", "1")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _install_client(monkeypatch, texts: list[str], usage: _Usage) -> _Models:
    global _MODELS
    models = _Models(texts=texts, usage=usage)
    _MODELS = models

    def _factory(api_key: str) -> _Client:
        client = _Client(api_key)
        client.models = models
        return client

    monkeypatch.setattr("app.src.services.llm_service.genai.Client", _factory)
    return models


def test_job_cap_defaults(monkeypatch):
    monkeypatch.delenv("QAP_MAX_MODEL_TURNS", raising=False)
    monkeypatch.delenv("QAP_MAX_ESTIMATED_COST_USD", raising=False)
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.max_model_turns == 12
        assert settings.max_estimated_cost_usd == 1.0
    finally:
        get_settings.cache_clear()


def test_non_positive_cap_is_rejected(monkeypatch):
    monkeypatch.setenv("QAP_MAX_MODEL_TURNS", "0")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="QAP_MAX_MODEL_TURNS"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_usage_records_prompt_completion_total_and_estimated_cost():
    response = _Response(
        "{}",
        _Usage(
            prompt_token_count=1_000,
            candidates_token_count=400,
            thoughts_token_count=100,
            total_token_count=1_500,
            cached_content_token_count=200,
        ),
    )
    usage = usage_from_response(response, "gemini-3.8-flash")
    assert usage.prompt_tokens == 1_000
    assert usage.completion_tokens == 500
    assert usage.total_tokens == 1_500
    expected = estimate_gemini_cost_usd(
        "gemini-3.8-flash",
        prompt_tokens=1_000,
        completion_tokens=500,
        cached_prompt_tokens=200,
    )
    assert usage.estimated_cost_usd == pytest.approx(expected)
    assert expected == pytest.approx((800 * 0.75 + 200 * 0.075 + 500 * 3.75) / 1_000_000)


def test_completion_includes_tokens_present_only_in_the_total():
    response = _Response(
        "{}",
        _Usage(prompt_token_count=10, total_token_count=25),
    )
    usage = usage_from_response(response, "gemini-3.8-flash")
    assert usage.prompt_tokens == 10
    assert usage.completion_tokens == 15
    assert usage.total_tokens == 25


def test_call_llm_records_usage_from_a_mocked_client(gemini_env, monkeypatch):
    models = _install_client(
        monkeypatch,
        texts=['{"ok": true}'],
        usage=_Usage(
            prompt_token_count=100,
            candidates_token_count=40,
            total_token_count=140,
        ),
    )
    text = call_llm("prompt")
    assert text == '{"ok": true}'
    assert models.calls == 1
    usage = last_llm_usage()
    assert usage is not None
    assert usage.prompt_tokens == 100
    assert usage.completion_tokens == 40
    assert usage.total_tokens == 140
    assert usage.estimated_cost_usd == pytest.approx((100 * 0.75 + 40 * 3.75) / 1_000_000)


def test_turn_cap_stops_before_the_next_call(gemini_env, monkeypatch):
    monkeypatch.setenv("QAP_MAX_MODEL_TURNS", "2")
    get_settings.cache_clear()
    models = _install_client(
        monkeypatch,
        texts=['{"ok": true}', '{"ok": true}'],
        usage=_Usage(prompt_token_count=10, candidates_token_count=5, total_token_count=15),
    )
    token = begin_job_llm_budget()
    try:
        call_llm("one")
        call_llm("two")
        with pytest.raises(LlmCapExceeded) as caught:
            call_llm("three")
    finally:
        end_job_llm_budget(token)

    assert models.calls == 2
    assert caught.value.cap == "model_turns"
    assert "Model turn cap reached (2)" in caught.value.reason
    assert "Stopped before the next Gemini call." in caught.value.reason


def test_cost_cap_stops_before_the_next_call(gemini_env, monkeypatch):
    monkeypatch.setenv("QAP_MAX_ESTIMATED_COST_USD", "0.0001")
    get_settings.cache_clear()
    models = _install_client(
        monkeypatch,
        texts=['{"ok": true}'],
        usage=_Usage(
            prompt_token_count=1_000,
            candidates_token_count=1_000,
            total_token_count=2_000,
        ),
    )
    token = begin_job_llm_budget()
    try:
        call_llm("one")
        with pytest.raises(LlmCapExceeded) as caught:
            call_llm("two")
    finally:
        end_job_llm_budget(token)

    assert models.calls == 1
    assert caught.value.cap == "estimated_cost"
    assert "Estimated cost cap reached ($0.0001)" in caught.value.reason
    assert "Stopped before the next Gemini call." in caught.value.reason


def test_unpriced_model_stops_before_the_call(gemini_env, monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-unpriced-test")
    get_settings.cache_clear()
    models = _install_client(
        monkeypatch,
        texts=['{"ok": true}'],
        usage=_Usage(prompt_token_count=1, candidates_token_count=1, total_token_count=2),
    )
    token = begin_job_llm_budget()
    try:
        with pytest.raises(LlmCapExceeded) as caught:
            call_llm("one")
    finally:
        end_job_llm_budget(token)

    assert models.calls == 0
    assert caught.value.cap == "unpriced_model"
    assert "gemini-unpriced-test" in caught.value.reason


def test_full_qa_flow_stops_on_turn_cap_beside_the_heal_cap(gemini_env, monkeypatch):
    monkeypatch.setenv("API_AUTH_TOKEN", "smoke-token")
    monkeypatch.setenv("QAP_MAX_MODEL_TURNS", "4")
    get_settings.cache_clear()
    models = _install_client(
        monkeypatch,
        texts=[
            VALID_TESTS_JSON,
            VALID_PLAYWRIGHT_JSON,
            VALID_ARTIFACT_CRITIC_NEEDS_FIX_JSON,
            VALID_AUTOMATION_DECISION_YES_JSON,
        ],
        usage=_Usage(prompt_token_count=100, candidates_token_count=20, total_token_count=120),
    )
    monkeypatch.setattr("app.src.routers.jira.jira_add_labels", lambda *_args, **_kwargs: {"ok": True})
    client = TestClient(app)
    response = client.post(
        "/jira/full-qa-flow",
        headers={"X-API-Key": "smoke-token"},
        json={
            "issueKey": "QAP-15",
            "acceptanceCriteria": "Given a login form, when credentials are valid, then the user reaches the dashboard.",
            "commentOnJira": False,
            "writePlaywrightFiles": False,
            "createAutomationTask": False,
        },
    )
    assert response.status_code == 200
    body = response.json()
    trace = body["executionTrace"]
    assert trace["maxHealAttempts"] == 3
    assert trace["retryReason"] == "llm_cap_reached"
    assert trace["retryCount"] == 0
    assert len(trace["attemptState"]["attempts"]) == 1
    assert "Model turn cap reached (4)" in trace["stopReason"]
    assert trace["llmUsage"]["callCount"] == 4
    assert trace["llmUsage"]["promptTokens"] == 400
    assert trace["llmUsage"]["completionTokens"] == 80
    assert trace["llmUsage"]["totalTokens"] == 480
    assert models.calls == 4
    assert body["remediationDecision"]["action"] == "heal"


def test_full_qa_flow_returns_cost_cap_reason_when_the_attempt_cannot_finish(
    gemini_env, monkeypatch
):
    monkeypatch.setenv("API_AUTH_TOKEN", "smoke-token")
    monkeypatch.setenv("QAP_MAX_ESTIMATED_COST_USD", "0.0001")
    get_settings.cache_clear()
    models = _install_client(
        monkeypatch,
        texts=[VALID_TESTS_JSON],
        usage=_Usage(
            prompt_token_count=1_000,
            candidates_token_count=1_000,
            total_token_count=2_000,
        ),
    )
    client = TestClient(app)
    response = client.post(
        "/jira/full-qa-flow",
        headers={"X-API-Key": "smoke-token"},
        json={
            "issueKey": "QAP-16",
            "acceptanceCriteria": "Given a login form, when credentials are valid, then the user reaches the dashboard.",
            "commentOnJira": False,
            "writePlaywrightFiles": False,
            "createAutomationTask": False,
        },
    )
    assert response.status_code == 409
    assert "Estimated cost cap reached" in response.json()["detail"]
    assert "Stopped before the next Gemini call." in response.json()["detail"]
    assert models.calls == 1
