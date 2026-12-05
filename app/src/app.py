from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import Response

from app.src.routers.dashboard import router as dashboard_router
from app.src.routers.generation import router as generation_router
from app.src.routers.jira import router as jira_router
from app.src.services.job_service import reconcile_stale_jobs
from app.src.settings import get_settings
from app.src.stores import get_job_store


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # In-process background tasks die with the process. A single worker marks
    # leftover pending/running jobs failed. Set RECONCILE_JOBS_ON_STARTUP=false
    # when several workers share one job store.
    if get_settings().reconcile_jobs_on_startup:
        reconcile_stale_jobs()
    yield


app = FastAPI(
    title="AI QA Engine",
    description=(
        "AI-driven QA automation API that generates structured scenarios, "
        "Playwright tests, and Jira automation artifacts."
    ),
    lifespan=lifespan,
)

app.include_router(generation_router)
app.include_router(jira_router)
app.include_router(dashboard_router)

# Fail fast on an unknown JOB_STORE_BACKEND before serving traffic.
get_job_store()


@app.middleware("http")
async def add_security_headers(request, call_next) -> Response:
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response
