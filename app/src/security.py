import secrets

from fastapi import Header, HTTPException

from app.src.settings import get_settings


def enforce_auth_configuration() -> None:
    """Fail fast when API auth is neither configured nor explicitly opted out."""
    settings = get_settings()
    if settings.api_auth_token:
        return
    if settings.allow_insecure_no_auth:
        return
    raise RuntimeError(
        "API_AUTH_TOKEN is required. Set API_AUTH_TOKEN to a long random token, "
        "or set ALLOW_INSECURE_NO_AUTH=true only for explicit local development."
    )


def require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    settings = get_settings()
    # Auth may be disabled only when ALLOW_INSECURE_NO_AUTH is explicitly set
    # and API_AUTH_TOKEN is empty (enforced at startup).
    if not settings.api_auth_token:
        return

    provided = x_api_key or ""
    expected = settings.api_auth_token
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")
