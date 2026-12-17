"""Validate the committed ISTQB manifest. Metadata only: no syllabus text."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

SCHEMA_VERSION = 1
ALLOWED_HOSTS = frozenset({"istqb.org", "sastqb.org.za"})
SHA256_WHEN_PRESENT = frozenset({"to verify", "verified"})
SHA256_WHEN_ABSENT = "missing"
SHA256_STATUSES = SHA256_WHEN_PRESENT | {SHA256_WHEN_ABSENT}
DOCUMENT_STATUSES = frozenset({"current", "superseded"})
LICENCE_CLASS = "licensed_reference"

TOP_LEVEL_FIELDS = frozenset({"schemaVersion", "documents"})
DOCUMENT_FIELDS = frozenset(
    {
        "id",
        "sourceName",
        "version",
        "versionLabel",
        "documentDate",
        "pageUrl",
        "downloadUrl",
        "mirrorPageUrl",
        "mirrorDownloadUrl",
        "sha256",
        "sha256Source",
        "sha256Status",
        "status",
        "lastChecked",
        "licenceClass",
    }
)
URL_FIELDS = ("pageUrl", "downloadUrl", "mirrorPageUrl", "mirrorDownloadUrl")

_VERSION = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_DOC_ID = re.compile(r"^[a-z][a-z0-9]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def repo_manifest_path(root: Path) -> Path:
    """Return the committed manifest path for a checkout."""
    return root / "app" / "rag_manifest" / "istqb_manifest.json"


def load_manifest(path: Path) -> tuple[dict[str, object] | None, list[str]]:
    """Read a manifest file and return ``(data, errors)``."""
    if not path.is_file():
        return None, [f"manifest file not found: {path}"]
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeError:
        return None, ["manifest file is not valid UTF-8"]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, [f"manifest is not JSON: {exc.msg}"]
    errors = validate_manifest(data)
    if errors:
        return None, errors
    return data, []


def validate_manifest(data: object) -> list[str]:
    """Return schema errors. An empty list means the document is valid."""
    if not isinstance(data, dict):
        return ["manifest: expected a JSON object"]
    errors: list[str] = []
    extra = set(data) - TOP_LEVEL_FIELDS
    if extra:
        errors.append("manifest: unknown fields " + ", ".join(sorted(extra)))
    missing = TOP_LEVEL_FIELDS - set(data)
    if missing:
        errors.append("manifest: missing fields " + ", ".join(sorted(missing)))
        return errors
    version = data.get("schemaVersion")
    if type(version) is not int or version != SCHEMA_VERSION:
        errors.append("schemaVersion: expected integer 1")
    documents = data.get("documents")
    if not isinstance(documents, list):
        errors.append("documents: expected a list")
        return errors
    if not documents:
        errors.append("documents: expected at least one entry")
        return errors
    seen_versions: set[tuple[str, str]] = set()
    seen_hashes: set[str] = set()
    current_ids: set[str] = set()
    for index, document in enumerate(documents):
        label = f"documents[{index}]"
        if not isinstance(document, dict):
            errors.append(f"{label}: expected an object")
            continue
        errors.extend(_document_errors(document, label))
        doc_id = document.get("id")
        doc_version = document.get("version")
        if isinstance(doc_id, str) and isinstance(doc_version, str):
            key = (doc_id, doc_version)
            if key in seen_versions:
                errors.append(f"{label}: duplicate id and version")
            seen_versions.add(key)
        digest = document.get("sha256")
        if isinstance(digest, str):
            if digest in seen_hashes:
                errors.append(f"{label}.sha256: duplicate digest")
            seen_hashes.add(digest)
        if document.get("status") == "current" and isinstance(doc_id, str):
            if doc_id in current_ids:
                errors.append(f"{label}: more than one current row for this id")
            current_ids.add(doc_id)
    return errors


def _document_errors(document: Mapping[str, object], label: str) -> list[str]:
    errors: list[str] = []
    extra = set(document) - DOCUMENT_FIELDS
    if extra:
        errors.append(f"{label}: unknown fields " + ", ".join(sorted(extra)))
    missing = DOCUMENT_FIELDS - set(document)
    if missing:
        errors.append(f"{label}: missing fields " + ", ".join(sorted(missing)))
        return errors
    errors.extend(_text_field(document, label, "id", pattern=_DOC_ID, detail="expected a lowercase id"))
    errors.extend(_text_field(document, label, "sourceName"))
    errors.extend(
        _text_field(
            document,
            label,
            "version",
            pattern=_VERSION,
            detail="expected a version like 4.0.1",
        )
    )
    version = document.get("version")
    version_label = document.get("versionLabel")
    if isinstance(version, str) and _VERSION.match(version):
        expected = f"v{version}"
        if version_label != expected:
            errors.append(f"{label}.versionLabel: expected {expected}")
    elif not isinstance(version_label, str) or not version_label:
        errors.append(f"{label}.versionLabel: expected a version label")
    errors.extend(_date_field(document, label, "documentDate"))
    errors.extend(_date_field(document, label, "lastChecked"))
    for field in URL_FIELDS:
        errors.extend(_url_field(document, label, field))
    errors.extend(_sha256_fields(document, label))
    errors.extend(_text_field(document, label, "sha256Source"))
    status = document.get("status")
    if status not in DOCUMENT_STATUSES:
        errors.append(f"{label}.status: expected current or superseded")
    if document.get("licenceClass") != LICENCE_CLASS:
        errors.append(f"{label}.licenceClass: expected {LICENCE_CLASS}")
    return errors


def _text_field(
    document: Mapping[str, object],
    label: str,
    field: str,
    *,
    pattern: re.Pattern[str] | None = None,
    detail: str = "expected a non-empty string",
) -> list[str]:
    value = document.get(field)
    if not isinstance(value, str) or not value.strip():
        return [f"{label}.{field}: {detail}"]
    if pattern is not None and pattern.match(value) is None:
        return [f"{label}.{field}: {detail}"]
    return []


def _date_field(document: Mapping[str, object], label: str, field: str) -> list[str]:
    value = document.get(field)
    if not isinstance(value, str) or _DATE.match(value) is None:
        return [f"{label}.{field}: expected YYYY-MM-DD"]
    try:
        date.fromisoformat(value)
    except ValueError:
        return [f"{label}.{field}: expected a real calendar date"]
    return []


def _url_field(document: Mapping[str, object], label: str, field: str) -> list[str]:
    value = document.get(field)
    if not isinstance(value, str) or not value:
        return [f"{label}.{field}: expected an https URL"]
    parsed = urlsplit(value)
    if parsed.scheme != "https":
        return [f"{label}.{field}: expected an https URL"]
    if parsed.username is not None or parsed.password is not None:
        return [f"{label}.{field}: must not include credentials"]
    if parsed.port is not None:
        return [f"{label}.{field}: must not include a port"]
    host = (parsed.hostname or "").rstrip(".")
    if host not in ALLOWED_HOSTS:
        allowed = " or ".join(sorted(ALLOWED_HOSTS))
        return [f"{label}.{field}: host must be {allowed}"]
    return []


def _sha256_fields(document: Mapping[str, object], label: str) -> list[str]:
    digest = document.get("sha256")
    status = document.get("sha256Status")
    errors: list[str] = []
    if status not in SHA256_STATUSES:
        allowed = ", ".join(sorted(SHA256_STATUSES))
        errors.append(f"{label}.sha256Status: expected one of {allowed}")
    if digest is None:
        if status != SHA256_WHEN_ABSENT:
            errors.append(
                f"{label}.sha256Status: expected {SHA256_WHEN_ABSENT!r} when sha256 is null"
            )
        return errors
    if not isinstance(digest, str) or _SHA256.match(digest) is None:
        errors.append(f"{label}.sha256: expected 64 lowercase hex characters or null")
    if status not in SHA256_WHEN_PRESENT:
        allowed = ", ".join(sorted(SHA256_WHEN_PRESENT))
        errors.append(f"{label}.sha256Status: expected one of {allowed} when sha256 is set")
    return errors


def main(argv: list[str] | None = None) -> int:
    """Validate one manifest file. Prints JSON on success and errors on stderr."""
    parser = argparse.ArgumentParser(prog="python -m app.src.rag.manifest")
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args(argv)
    data, errors = load_manifest(args.manifest)
    if errors or data is None:
        print("\n".join(errors), file=sys.stderr)
        return 1
    documents = data["documents"]
    count = len(documents) if isinstance(documents, list) else 0
    json.dump({"status": "ok", "documents": count}, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
