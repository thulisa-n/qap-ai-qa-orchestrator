"""Per-tenant SQLite paths and licence classes.

Each tenant owns one SQLite file. Private tenants live under
``data/private/index/`` (gitignored). Synthetic demo indexes live under
``data/index/`` and can be rebuilt from the committed samples.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app.src.rag.loader import repo_root as default_repo_root
from app.src.rag.provider_policy import (
    LICENSED_REFERENCE,
    OWNER_PRIVATE,
    SYNTHETIC,
    LicenceClass,
    normalise_licence_class,
)

TENANT_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


class TenantError(ValueError):
    """Raised when a tenant id is invalid or unknown."""


@dataclass(frozen=True)
class TenantSpec:
    """One retrieval library: id, licence class, and SQLite path."""

    tenant_id: str
    licence_class: LicenceClass
    db_relative: str
    label: str

    def db_path(self, root: Path | None = None) -> Path:
        base = (root or default_repo_root()).resolve()
        return (base / self.db_relative).resolve()

    @property
    def is_private(self) -> bool:
        return self.licence_class in {LICENSED_REFERENCE, OWNER_PRIVATE}


TENANTS: dict[str, TenantSpec] = {
    "default": TenantSpec(
        tenant_id="default",
        licence_class=SYNTHETIC,
        db_relative="data/index/default.sqlite",
        label="PetPal",
    ),
    "booknook": TenantSpec(
        tenant_id="booknook",
        licence_class=SYNTHETIC,
        db_relative="data/index/booknook.sqlite",
        label="BookNook",
    ),
    "istqb-reference": TenantSpec(
        tenant_id="istqb-reference",
        licence_class=LICENSED_REFERENCE,
        db_relative="data/private/index/istqb-reference.sqlite",
        label="ISTQB reference",
    ),
    "owner-notes": TenantSpec(
        tenant_id="owner-notes",
        licence_class=OWNER_PRIVATE,
        db_relative="data/private/index/owner-notes.sqlite",
        label="Owner notes",
    ),
}


def validate_tenant_id(tenant_id: str) -> str:
    """Validate the path-safe tenant id shape from the design."""
    value = (tenant_id or "").strip()
    if not TENANT_ID_RE.fullmatch(value):
        raise TenantError(
            "tenant_id must be 1 to 32 characters of lowercase letters, "
            "digits, hyphen, or underscore."
        )
    return value


def get_tenant(tenant_id: str) -> TenantSpec:
    """Return a registered tenant or raise ``TenantError``."""
    key = validate_tenant_id(tenant_id)
    try:
        return TENANTS[key]
    except KeyError as exc:
        known = ", ".join(sorted(TENANTS))
        raise TenantError(f"Unknown tenant {tenant_id!r}. Known tenants: {known}.") from exc


def licence_class_for(tenant_id: str) -> LicenceClass:
    """Licence class stored with the tenant."""
    return get_tenant(tenant_id).licence_class


def ensure_tenant_matches_licence(tenant_id: str, licence_class: str) -> TenantSpec:
    """Confirm chunk metadata licence class matches the tenant registry."""
    spec = get_tenant(tenant_id)
    normalised = normalise_licence_class(licence_class)
    if spec.licence_class != normalised:
        raise TenantError(
            f"Tenant {tenant_id!r} is licence class {spec.licence_class!r}, "
            f"not {licence_class!r}."
        )
    return spec
