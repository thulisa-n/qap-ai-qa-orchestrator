"""JSON stdin harness for offline ISTQB watcher pytest checks.

``app/tests`` must not import ``app.src.rag``. Tests drive this module with
``python -m app.src.rag.offline_istqb_watcher_harness``. Fake HTTP only; the
harness fails if a real network connection is attempted.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from app.src.rag.istqb_watcher import (
    DEFAULT_USER_AGENT,
    DOC_ID,
    HttpResponse,
    NetworkGuard,
    NullGitHubOps,
    WatcherError,
    parse_syllabus_page,
    robots_url_for,
    run_watch,
    write_manifest,
)
from app.src.rag.manifest import validate_manifest

# Invented labels only — fixtures must never contain ISTQB syllabus text.
TEST_LINK_PATTERN = re.compile(
    r"Demo\s+Cert\s+Guide\s+v(?P<version>\d+\.\d+\.\d+)",
    re.IGNORECASE,
)


class ScriptedTransport:
    """Serve fixture bodies / scripted status codes. No real sockets."""

    def __init__(self, routes: dict[str, Any]):
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url: str, *, headers: dict[str, str], timeout: float) -> HttpResponse:
        self.calls.append(url)
        entry = self.routes.get(url)
        if entry is None:
            path = urlsplit(url).path
            entry = self.routes.get(path)
        if entry is None:
            raise LookupError(f"No scripted response for {url}")
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, dict):
            status = int(entry.get("status", 200))
            text = str(entry.get("text", ""))
            if entry.get("error") == "timeout":
                raise TimeoutError("scripted timeout")
            if entry.get("error") == "connection":
                raise OSError("scripted connection error")
            return HttpResponse(status_code=status, text=text, url=url)
        return HttpResponse(status_code=200, text=str(entry), url=url)


def _fixtures_dir(payload: dict[str, Any]) -> Path:
    raw = payload.get("fixtures_dir")
    if raw:
        return Path(str(raw))
    return Path(__file__).resolve().parents[3] / "app" / "tests" / "fixtures" / "istqb_watch"


def _base_manifest(version: str = "9.1.0", download_id_value: str = "1001") -> dict[str, object]:
    # URL hosts must stay on the manifest allow-list; link text in HTML fixtures
    # uses invented "Demo Cert Guide" labels with zero syllabus wording.
    return {
        "schemaVersion": 1,
        "documents": [
            {
                "id": DOC_ID,
                "sourceName": "Demo Certification Guide",
                "version": version,
                "versionLabel": f"v{version}",
                "documentDate": "2025-01-15",
                "pageUrl": "https://istqb.org/certifications/demo-cert-guide/",
                "downloadUrl": (
                    f"https://istqb.org/?sdm_process_download=1&download_id={download_id_value}"
                ),
                "mirrorPageUrl": "https://sastqb.org.za/demo-cert/",
                "mirrorDownloadUrl": "https://sastqb.org.za/wp-content/uploads/demo.pdf",
                "sha256": "a" * 64,
                "sha256Source": "synthetic fixture",
                "sha256Status": "to verify",
                "status": "current",
                "lastChecked": "2025-01-15",
                "licenceClass": "licensed_reference",
            }
        ],
    }


def _write_manifest(work: Path, data: dict[str, object]) -> Path:
    path = work / "app" / "rag_manifest" / "istqb_manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_manifest(path, data)
    errors = validate_manifest(data)
    if errors:
        raise RuntimeError("fixture manifest invalid: " + "; ".join(errors))
    return path


def _read(fixtures: Path, name: str) -> str:
    return (fixtures / name).read_text(encoding="utf-8")


def _transport_for(
    fixtures: Path,
    page_file: str,
    robots_file: str,
    *,
    page_status: int | None = None,
    robots_status: int | None = None,
    page_error: str | None = None,
    robots_error: str | None = None,
    page_url: str,
) -> ScriptedTransport:
    robots_url = robots_url_for(page_url)
    routes: dict[str, Any] = {}
    if robots_error:
        routes[robots_url] = {"error": robots_error}
    else:
        routes[robots_url] = {
            "status": robots_status or 200,
            "text": _read(fixtures, robots_file),
        }
    if page_error:
        routes[page_url] = {"error": page_error}
    else:
        routes[page_url] = {
            "status": page_status or 200,
            "text": _read(fixtures, page_file),
        }
    return ScriptedTransport(routes)


def _snapshot_tree(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in root.rglob("*"):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            files[rel] = path.read_text(encoding="utf-8")
    return files


def _changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    changed: list[str] = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            changed.append(key)
    return changed


def _run_case(
    payload: dict[str, Any],
    *,
    page_file: str,
    robots_file: str = "robots_allow.txt",
    manifest_version: str = "9.1.0",
    download_id_value: str = "1001",
    page_status: int | None = None,
    robots_status: int | None = None,
    page_error: str | None = None,
    robots_error: str | None = None,
    existing_pr_versions: set[str] | None = None,
    consecutive_failures: int = 0,
    open_pr: bool = True,
    link_pattern: re.Pattern[str] | None = None,
) -> dict[str, Any]:
    fixtures = _fixtures_dir(payload)
    work = Path(str(payload["work_root"]))
    work.mkdir(parents=True, exist_ok=True)
    data = _base_manifest(manifest_version, download_id_value)
    manifest_path = _write_manifest(work, data)
    page_url = str(data["documents"][0]["pageUrl"])
    transport = _transport_for(
        fixtures,
        page_file,
        robots_file,
        page_status=page_status,
        robots_status=robots_status,
        page_error=page_error,
        robots_error=robots_error,
        page_url=page_url,
    )
    github = NullGitHubOps(
        existing_versions=set(existing_pr_versions or set()),
        consecutive_failures=consecutive_failures,
    )
    summary_path = work / "summary.md"
    before = _snapshot_tree(work)
    with NetworkGuard() as guard:
        result = run_watch(
            repo_root=work,
            transport=transport,
            github=github,
            manifest_path=manifest_path,
            user_agent=DEFAULT_USER_AGENT,
            link_pattern=link_pattern or TEST_LINK_PATTERN,
            timeout=0.05,
            retry_pause=0.0,
            open_pr=open_pr,
            checked_on="2026-03-01",
            summary_path=summary_path,
        )
    after = _snapshot_tree(work)
    changed = _changed_paths(before, after)
    content_changed = [p for p in changed if p != "summary.md"]
    return {
        "outcome": result.outcome,
        "warning_code": result.warning_code,
        "changed_files": result.changed_files,
        "content_changed": content_changed,
        "branch": result.branch,
        "pr_url": result.pr_url,
        "pr_created": github.created,
        "network_attempts": guard.attempts,
        "http_calls": transport.calls,
        "summary": summary_path.read_text(encoding="utf-8") if summary_path.is_file() else "",
        "parsed_version": result.parsed.version if result.parsed else None,
        "parsed_download_url": result.parsed.download_url if result.parsed else None,
        "manifest": json.loads(manifest_path.read_text(encoding="utf-8")),
    }


def mode_same_version(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="same_version.html")


def mode_same_version_link_changed(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="same_version_link_changed.html")


def mode_new_version(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="new_version.html")


def mode_older_version(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="older_version.html")


def mode_missing_entry(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="missing_entry.html")


def mode_changed_markup_same_data(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="changed_markup_same_data.html")


def mode_malformed_html(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="malformed.html")


def mode_robots_disallow(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(
        payload,
        page_file="same_version.html",
        robots_file="robots_disallow.txt",
    )


def mode_http_403(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="same_version.html", page_status=403)


def mode_http_429(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(payload, page_file="same_version.html", page_status=429)


def mode_timeout_then_ok(payload: dict[str, Any]) -> dict[str, Any]:
    """First page GET times out; retry succeeds (single retry path)."""
    fixtures = _fixtures_dir(payload)
    work = Path(str(payload["work_root"]))
    data = _base_manifest()
    manifest_path = _write_manifest(work, data)
    page_url = str(data["documents"][0]["pageUrl"])
    robots_url = robots_url_for(page_url)
    html = _read(fixtures, "same_version.html")
    robots = _read(fixtures, "robots_allow.txt")

    class FlakyTransport:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.page_hits = 0

        def get(self, url: str, *, headers: dict[str, str], timeout: float) -> HttpResponse:
            self.calls.append(url)
            if url == robots_url:
                return HttpResponse(200, robots, url)
            if url == page_url:
                self.page_hits += 1
                if self.page_hits == 1:
                    raise TimeoutError("first page fetch times out")
                return HttpResponse(200, html, url)
            raise LookupError(url)

    transport = FlakyTransport()
    github = NullGitHubOps()
    summary_path = work / "summary.md"
    with NetworkGuard() as guard:
        result = run_watch(
            repo_root=work,
            transport=transport,
            github=github,
            manifest_path=manifest_path,
            link_pattern=TEST_LINK_PATTERN,
            timeout=0.05,
            retry_pause=0.0,
            open_pr=False,
            summary_path=summary_path,
        )
    return {
        "outcome": result.outcome,
        "warning_code": result.warning_code,
        "http_calls": transport.calls,
        "network_attempts": guard.attempts,
        "page_hits": transport.page_hits,
        "summary": summary_path.read_text(encoding="utf-8"),
    }


def mode_http_503_then_fail(payload: dict[str, Any]) -> dict[str, Any]:
    fixtures = _fixtures_dir(payload)
    work = Path(str(payload["work_root"]))
    data = _base_manifest()
    manifest_path = _write_manifest(work, data)
    page_url = str(data["documents"][0]["pageUrl"])
    robots_url = robots_url_for(page_url)
    robots = _read(fixtures, "robots_allow.txt")

    class Always503:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get(self, url: str, *, headers: dict[str, str], timeout: float) -> HttpResponse:
            self.calls.append(url)
            if url == robots_url:
                return HttpResponse(200, robots, url)
            return HttpResponse(503, "nope", url)

    transport = Always503()
    github = NullGitHubOps(consecutive_failures=3)
    summary_path = work / "summary.md"
    before = _snapshot_tree(work)
    with NetworkGuard() as guard:
        result = run_watch(
            repo_root=work,
            transport=transport,
            github=github,
            manifest_path=manifest_path,
            link_pattern=TEST_LINK_PATTERN,
            timeout=0.05,
            retry_pause=0.0,
            open_pr=False,
            summary_path=summary_path,
        )
    after = _snapshot_tree(work)
    return {
        "outcome": result.outcome,
        "warning_code": result.warning_code,
        "http_calls": transport.calls,
        "network_attempts": guard.attempts,
        "content_changed": _changed_paths(before, after),
        "summary": summary_path.read_text(encoding="utf-8"),
        "page_get_count": sum(1 for u in transport.calls if u == page_url),
    }


def mode_new_version_pr_exists(payload: dict[str, Any]) -> dict[str, Any]:
    return _run_case(
        payload,
        page_file="new_version.html",
        existing_pr_versions={"9.2.0"},
    )


def mode_manifest_hash_cli(payload: dict[str, Any]) -> dict[str, Any]:
    work = Path(str(payload["work_root"]))
    work.mkdir(parents=True, exist_ok=True)
    target = work / "sample.bin"
    target.write_bytes(b"demo-cert-fixture-bytes")
    return {"path": str(target)}


def mode_parse_only(payload: dict[str, Any]) -> dict[str, Any]:
    fixtures = _fixtures_dir(payload)
    html = _read(fixtures, str(payload["page_file"]))
    page_url = str(payload.get("page_url", "https://istqb.org/certifications/demo-cert-guide/"))
    with NetworkGuard() as guard:
        try:
            parsed = parse_syllabus_page(html, page_url=page_url, link_pattern=TEST_LINK_PATTERN)
            return {
                "ok": True,
                "version": parsed.version,
                "download_url": parsed.download_url,
                "document_date": parsed.document_date,
                "network_attempts": guard.attempts,
            }
        except WatcherError as exc:
            return {
                "ok": False,
                "code": exc.code,
                "message": exc.message,
                "network_attempts": guard.attempts,
            }


MODES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "same_version": mode_same_version,
    "same_version_link_changed": mode_same_version_link_changed,
    "new_version": mode_new_version,
    "older_version": mode_older_version,
    "missing_entry": mode_missing_entry,
    "changed_markup_same_data": mode_changed_markup_same_data,
    "malformed_html": mode_malformed_html,
    "robots_disallow": mode_robots_disallow,
    "http_403": mode_http_403,
    "http_429": mode_http_429,
    "timeout_then_ok": mode_timeout_then_ok,
    "http_503_then_fail": mode_http_503_then_fail,
    "new_version_pr_exists": mode_new_version_pr_exists,
    "manifest_hash_cli": mode_manifest_hash_cli,
    "parse_only": mode_parse_only,
}


def main() -> int:
    payload = json.loads(sys.stdin.read() or "{}")
    mode = str(payload.get("mode") or "")
    handler = MODES.get(mode)
    if handler is None:
        print(json.dumps({"error": f"unknown mode {mode!r}"}))
        return 2
    result = handler(payload)
    if result.get("network_attempts"):
        raise RuntimeError(
            "Offline ISTQB watcher harness attempted a real network connection: "
            + ", ".join(result["network_attempts"])
        )
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
