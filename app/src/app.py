import importlib
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.src.middleware_limits import enforce_request_limits
from app.src.routers.dashboard import router as dashboard_router
from app.src.routers.generation import router as generation_router
from app.src.routers.jira import router as jira_router
from app.src.security import enforce_auth_configuration
from app.src.services.job_service import reconcile_stale_jobs
from app.src.settings import get_settings
from app.src.stores import get_job_store


@asynccontextmanager
async def lifespan(_app: FastAPI):
    enforce_auth_configuration()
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
    # Docs stay registered for explicit local enablement, but are gated below.
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

app.include_router(generation_router)
app.include_router(jira_router)
app.include_router(dashboard_router)


def _include_rag_router(application: FastAPI) -> None:
    """Mount ``/rag`` without a static import of ``app.src.rag`` (import guard).

    Jobs that install only ``app/requirements.txt`` (for example DynamoDB store
    tests) keep serving the existing routes. RAG extras stay in
    ``app/requirements-rag.txt``.
    """
    try:
        importlib.import_module("langchain_core")
    except ImportError:
        return
    module = importlib.import_module("app.src.rag.http_router")
    application.include_router(module.router)


_include_rag_router(app)

# Fail fast on an unknown JOB_STORE_BACKEND before serving traffic.
get_job_store()


def _is_docs_path(path: str) -> bool:
    return (
        path == "/openapi.json"
        or path == "/docs"
        or path == "/redoc"
        or path.startswith("/docs/")
        or path.startswith("/redoc/")
    )


@app.middleware("http")
async def gate_api_docs(request: Request, call_next) -> Response:
    if _is_docs_path(request.url.path) and not get_settings().enable_api_docs:
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    return await call_next(request)


@app.middleware("http")
async def apply_request_limits(request: Request, call_next) -> Response:
    return await enforce_request_limits(request, call_next)


@app.middleware("http")
async def add_security_headers(request, call_next) -> Response:
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response
