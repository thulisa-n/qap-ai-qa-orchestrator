import asyncio

from app.src.app import lifespan
from app.src.services.job_service import STALE_JOB_REASON, create_job, get_job, mark_job_running
from app.src.settings import get_settings


def test_reconcile_defaults_to_true(monkeypatch):
    monkeypatch.delenv("RECONCILE_JOBS_ON_STARTUP", raising=False)
    get_settings.cache_clear()
    assert get_settings().reconcile_jobs_on_startup is True


def test_reconcile_flag_false(monkeypatch):
    monkeypatch.setenv("RECONCILE_JOBS_ON_STARTUP", "false")
    get_settings.cache_clear()
    assert get_settings().reconcile_jobs_on_startup is False


def test_lifespan_skips_reconcile_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("RECONCILE_JOBS_ON_STARTUP", "false")
    monkeypatch.setenv("JOB_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("JOB_DB_PATH", str(tmp_path / "jobs.db"))
    get_settings.cache_clear()
    create_job(job_id="still-running", issue_key="QAP-1")
    mark_job_running("still-running")

    async def _start() -> None:
        async with lifespan(None):
            return

    asyncio.run(_start())
    job = get_job("still-running")
    assert job is not None
    assert job["status"] == "running"


def test_lifespan_fails_stuck_jobs_when_enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("RECONCILE_JOBS_ON_STARTUP", "true")
    monkeypatch.setenv("JOB_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("JOB_DB_PATH", str(tmp_path / "jobs.db"))
    get_settings.cache_clear()
    create_job(job_id="stuck", issue_key="QAP-9")

    async def _start() -> None:
        async with lifespan(None):
            return

    asyncio.run(_start())
    job = get_job("stuck")
    assert job is not None
    assert job["status"] == "failed"
    assert job["error"] == STALE_JOB_REASON
