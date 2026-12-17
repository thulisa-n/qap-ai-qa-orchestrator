import os
import sys
from pathlib import Path

import pytest


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


@pytest.fixture(autouse=True)
def _isolated_job_db(tmp_path, monkeypatch):
    """Keep TestClient startup off a developer's real job database."""
    from app.src.middleware_limits import reset_rate_limiter_for_tests
    from app.src.settings import get_settings

    monkeypatch.setenv("JOB_DB_PATH", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("JOB_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("RECONCILE_JOBS_ON_STARTUP", "false")
    # Auth is required at startup unless ALLOW_INSECURE_NO_AUTH is set.
    # Tests that need a specific token overwrite this value.
    if not os.getenv("API_AUTH_TOKEN") and not os.getenv("ALLOW_INSECURE_NO_AUTH"):
        monkeypatch.setenv("API_AUTH_TOKEN", "test-api-token")
    # Keep the suite clear of default rate-limit 429s.
    monkeypatch.setenv("QAP_RATE_LIMIT_REQUESTS", "100000")
    monkeypatch.setenv("QAP_MAX_REQUEST_BODY_BYTES", "1048576")
    get_settings.cache_clear()
    reset_rate_limiter_for_tests()
    yield
    get_settings.cache_clear()
    reset_rate_limiter_for_tests()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "dynamodb: tests that run against DynamoDB Local",
    )
