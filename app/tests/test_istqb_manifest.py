"""Offline schema checks for the committed ISTQB manifest.

The file is metadata only. These tests do not fetch pages and do not import
the RAG package: they run ``python -m app.src.rag.manifest``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / "app" / "rag_manifest" / "istqb_manifest.json"
CTFL_SHA256 = "3b072f81db5c7671aadacc42553e726faa93913a969cc7a89e9dc28c2318d1f1"
ALLOWED_HOSTS = {"istqb.org", "sastqb.org.za"}
URL_FIELDS = ("pageUrl", "downloadUrl", "mirrorPageUrl", "mirrorDownloadUrl")

EXPECTED_DOCUMENT = {
    "id": "ctfl",
    "sourceName": "ISTQB Certified Tester Foundation Level Syllabus",
    "version": "4.0.1",
    "versionLabel": "v4.0.1",
    "documentDate": "2024-09-15",
    "pageUrl": "https://istqb.org/certifications/certified-tester-foundation-level-ctfl-v4-0/",
    "downloadUrl": "https://istqb.org/?sdm_process_download=1&download_id=3345",
    "mirrorPageUrl": "https://sastqb.org.za/istqb-certification/istqb-ctfl-foundation/",
    "mirrorDownloadUrl": "https://sastqb.org.za/wp-content/uploads/2026/05/ISTQB_CTFL_Syllabus_v4.0.1-1.pdf",
    "sha256": CTFL_SHA256,
    "sha256Source": "computed locally from the istqb.org download on 2026-12-13",
    "sha256Status": "to verify",
    "status": "current",
    "lastChecked": "2026-12-13",
    "licenceClass": "licensed_reference",
}


def _validate(path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "app.src.rag.manifest", str(path)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "istqb_manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _copy() -> dict:
    return json.loads(json.dumps({"schemaVersion": 1, "documents": [dict(EXPECTED_DOCUMENT)]}))


def test_committed_manifest_matches_the_schema_and_ctfl_row():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert data == {"schemaVersion": 1, "documents": [EXPECTED_DOCUMENT]}
    document = data["documents"][0]
    assert document["sha256"] == CTFL_SHA256
    assert document["sha256Status"] == "to verify"
    assert document["version"] == "4.0.1"
    assert document["licenceClass"] == "licensed_reference"
    for field in URL_FIELDS:
        parsed = urlsplit(document[field])
        assert parsed.scheme == "https"
        assert parsed.hostname in ALLOWED_HOSTS
    result = _validate(MANIFEST)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "ok", "documents": 1}


def test_schema_rejects_missing_fields_bad_versions_and_unknown_keys(tmp_path: Path):
    missing = _copy()
    del missing["documents"][0]["sourceName"]
    result = _validate(_write(tmp_path, missing))
    assert result.returncode != 0
    assert "sourceName" in result.stderr

    short_version = _copy()
    short_version["documents"][0]["version"] = "4.0"
    result = _validate(_write(tmp_path, short_version))
    assert result.returncode != 0
    assert "4.0.1" in result.stderr

    label = _copy()
    label["documents"][0]["versionLabel"] = "v4.0.2"
    result = _validate(_write(tmp_path, label))
    assert result.returncode != 0
    assert "v4.0.1" in result.stderr

    extra = _copy()
    extra["notes"] = "not part of the schema"
    result = _validate(_write(tmp_path, extra))
    assert result.returncode != 0
    assert "unknown fields" in result.stderr

    extra_doc = _copy()
    extra_doc["documents"][0]["excerpt"] = "not allowed"
    result = _validate(_write(tmp_path, extra_doc))
    assert result.returncode != 0
    assert "unknown fields" in result.stderr

    wrong_version = _copy()
    wrong_version["schemaVersion"] = "1"
    result = _validate(_write(tmp_path, wrong_version))
    assert result.returncode != 0
    assert "schemaVersion" in result.stderr


def test_schema_allows_only_istqb_and_sastqb_hosts(tmp_path: Path):
    host_cases = [
        ("pageUrl", "https://example.com/syllabus"),
        ("downloadUrl", "https://istqb.org.evil.com/file.pdf"),
        ("mirrorPageUrl", "https://www.istqb.org/page"),
        ("mirrorDownloadUrl", "https://downloads.sastqb.org.za/file.pdf"),
    ]
    for field, url in host_cases:
        data = _copy()
        data["documents"][0][field] = url
        result = _validate(_write(tmp_path, data))
        assert result.returncode != 0, url
        assert "istqb.org" in result.stderr
        assert "sastqb.org.za" in result.stderr

    scheme = _copy()
    scheme["documents"][0]["pageUrl"] = "http://istqb.org/page"
    result = _validate(_write(tmp_path, scheme))
    assert result.returncode != 0
    assert "https" in result.stderr

    credentials = _copy()
    credentials["documents"][0]["downloadUrl"] = "https://user:pass@istqb.org/file"
    result = _validate(_write(tmp_path, credentials))
    assert result.returncode != 0
    assert "credentials" in result.stderr

    port = _copy()
    port["documents"][0]["mirrorPageUrl"] = "https://sastqb.org.za:8443/page"
    result = _validate(_write(tmp_path, port))
    assert result.returncode != 0
    assert "port" in result.stderr

    accepted = _copy()
    accepted["documents"][0]["sha256Status"] = "verified"
    result = _validate(_write(tmp_path, accepted))
    assert result.returncode == 0, result.stderr


def test_schema_sha256_is_lowercase_hex_or_null_and_status_matches(tmp_path: Path):
    upper = _copy()
    upper["documents"][0]["sha256"] = CTFL_SHA256.upper()
    result = _validate(_write(tmp_path, upper))
    assert result.returncode != 0
    assert "64 lowercase hex" in result.stderr

    short = _copy()
    short["documents"][0]["sha256"] = "abc123"
    result = _validate(_write(tmp_path, short))
    assert result.returncode != 0
    assert "64 lowercase hex" in result.stderr

    pending = _copy()
    pending["documents"][0]["sha256Status"] = "pending"
    result = _validate(_write(tmp_path, pending))
    assert result.returncode != 0
    assert "missing" in result.stderr
    assert "to verify" in result.stderr
    assert "verified" in result.stderr

    missing_status = _copy()
    missing_status["documents"][0]["sha256Status"] = "missing"
    result = _validate(_write(tmp_path, missing_status))
    assert result.returncode != 0
    assert "to verify" in result.stderr
    assert "verified" in result.stderr

    null_kept = _copy()
    null_kept["documents"][0]["sha256"] = None
    null_kept["documents"][0]["sha256Status"] = "to verify"
    result = _validate(_write(tmp_path, null_kept))
    assert result.returncode != 0
    assert "missing" in result.stderr

    null_ok = _copy()
    null_ok["documents"][0]["sha256"] = None
    null_ok["documents"][0]["sha256Status"] = "missing"
    result = _validate(_write(tmp_path, null_ok))
    assert result.returncode == 0, result.stderr

    verified = _copy()
    verified["documents"][0]["sha256Status"] = "verified"
    result = _validate(_write(tmp_path, verified))
    assert result.returncode == 0, result.stderr


def test_schema_rejects_bad_dates_licence_and_duplicate_current_rows(tmp_path: Path):
    bad_date = _copy()
    bad_date["documents"][0]["documentDate"] = "2024-02-31"
    result = _validate(_write(tmp_path, bad_date))
    assert result.returncode != 0
    assert "documentDate" in result.stderr

    licence = _copy()
    licence["documents"][0]["licenceClass"] = "owner_private"
    result = _validate(_write(tmp_path, licence))
    assert result.returncode != 0
    assert "licensed_reference" in result.stderr

    draft = _copy()
    draft["documents"][0]["status"] = "draft"
    result = _validate(_write(tmp_path, draft))
    assert result.returncode != 0
    assert "current or superseded" in result.stderr

    duplicate = _copy()
    other = dict(EXPECTED_DOCUMENT)
    other["version"] = "4.0.2"
    other["versionLabel"] = "v4.0.2"
    other["sha256"] = "a" * 64
    other["sha256Status"] = "verified"
    duplicate["documents"].append(other)
    result = _validate(_write(tmp_path, duplicate))
    assert result.returncode != 0
    assert "current" in result.stderr
