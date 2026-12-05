import sys
from pathlib import Path

import pytest


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


@pytest.fixture(autouse=True)
def _isolated_job_db(tmp_path, monkeypatch):
    """Keep TestClient startup off a developer's real job database."""
    from app.src.settings import get_settings

    monkeypatch.setenv("JOB_DB_PATH", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("JOB_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("RECONCILE_JOBS_ON_STARTUP", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "dynamodb: tests that run against DynamoDB Local",
    )
