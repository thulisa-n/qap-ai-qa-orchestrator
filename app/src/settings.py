import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


def _non_negative_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a non-negative integer") from exc
    if value < 0:
        raise RuntimeError(f"{name} must be a non-negative integer")
    return value


def _positive_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive number") from exc
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive number")
    return value


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
load_dotenv(ENV_PATH)


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str | None
    gemini_model: str
    max_model_turns: int
    max_estimated_cost_usd: float
    api_auth_token: str | None
    allow_insecure_no_auth: bool
    enable_api_docs: bool
    max_request_body_bytes: int
    rate_limit_requests: int
    rate_limit_window_seconds: int
    jira_base_url: str | None
    jira_email: str | None
    jira_api_token: str | None
    jira_project_key: str | None
    base_url: str | None
    job_store_backend: str
    job_db_path: str
    dynamodb_endpoint: str | None
    dynamodb_table: str
    aws_default_region: str
    reconcile_jobs_on_startup: bool


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    default_job_db_path = str(BASE_DIR / ".data" / "jobs.db")
    raw_token = os.getenv("API_AUTH_TOKEN")
    api_auth_token = raw_token.strip() if raw_token and raw_token.strip() else None
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY"),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
        # One full QA pass calls Gemini four times (scenarios, Playwright, critic,
        # automation decision). Three heal attempts is twelve calls. The turn cap
        # sits on that ceiling; the heal cap in the QA flow still stops at three.
        max_model_turns=_positive_int("QAP_MAX_MODEL_TURNS", 12),
        max_estimated_cost_usd=_positive_float("QAP_MAX_ESTIMATED_COST_USD", 1.0),
        api_auth_token=api_auth_token,
        # Explicit local-dev opt-in only. Production must set API_AUTH_TOKEN.
        allow_insecure_no_auth=_env_flag("ALLOW_INSECURE_NO_AUTH", False),
        # API docs/OpenAPI stay off unless explicitly enabled for local debugging.
        enable_api_docs=_env_flag("QAP_ENABLE_API_DOCS", False),
        # Default 1 MiB body cap; raise via env for unusual legitimate payloads.
        max_request_body_bytes=_positive_int("QAP_MAX_REQUEST_BODY_BYTES", 1_048_576),
        # 0 disables rate limiting. Default is high enough for normal API use and
        # pytest; tighten in production via env.
        rate_limit_requests=_non_negative_int("QAP_RATE_LIMIT_REQUESTS", 300),
        rate_limit_window_seconds=_positive_int("QAP_RATE_LIMIT_WINDOW_SECONDS", 60),
        jira_base_url=os.getenv("JIRA_BASE_URL"),
        jira_email=os.getenv("JIRA_EMAIL"),
        jira_api_token=os.getenv("JIRA_API_TOKEN"),
        jira_project_key=os.getenv("JIRA_PROJECT_KEY"),
        base_url=os.getenv("BASE_URL"),
        job_store_backend=os.getenv("JOB_STORE_BACKEND", "sqlite"),
        job_db_path=os.getenv("JOB_DB_PATH", default_job_db_path),
        dynamodb_endpoint=os.getenv("DYNAMODB_ENDPOINT") or None,
        dynamodb_table=os.getenv("DYNAMODB_TABLE", "qap-store"),
        aws_default_region=os.getenv("AWS_DEFAULT_REGION") or os.getenv("AWS_REGION") or "us-east-1",
        reconcile_jobs_on_startup=_env_flag("RECONCILE_JOBS_ON_STARTUP", True),
    )
