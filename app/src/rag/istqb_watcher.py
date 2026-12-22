"""ISTQB CTFL page/version watcher (no PDF download).

Weekly GitHub Actions job: read robots.txt, GET the CTFL page once (one
retry on timeout/5xx only), parse the syllabus version and download link,
compare with ``app/rag_manifest/istqb_manifest.json``, and either write a
job-summary note or open a manifest-only review PR. Never fetches the PDF,
never uploads page HTML as an artifact, and never merges.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Mapping, Protocol, Sequence
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from app.src.rag.manifest import load_manifest, repo_manifest_path, validate_manifest

DEFAULT_USER_AGENT = (
    "qap-ai-qa-orchestrator-istqb-watcher "
    "(+https://github.com/thulisa-n/qap-ai-qa-orchestrator)"
)
DEFAULT_LINK_PATTERN = re.compile(
    r"ISTQB\s+CTFL\s+Syllabus\s+v(?P<version>\d+\.\d+\.\d+)",
    re.IGNORECASE,
)
RELEASE_NOTES_DATE = re.compile(
    r"Release\s+Notes[^0-9]*(?P<date>\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
VERSION_TRIPLE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
DOC_ID = "ctfl"
TIMEOUT_S = 20.0
RETRY_PAUSE_S = 2.0
CONSECUTIVE_FAILURE_THRESHOLD = 3

OUTCOME_NO_CHANGE = "no_change"
OUTCOME_LINK_CHANGED = "link_id_changed"
OUTCOME_NEW_VERSION = "new_version"
OUTCOME_PR_EXISTS = "pr_already_open"
OUTCOME_WARNING = "warning"

WARN_UNREACHABLE = "unreachable"
WARN_FORBIDDEN = "http_forbidden"
WARN_RATE_LIMITED = "http_rate_limited"
WARN_LAYOUT = "layout_changed"
WARN_OLDER_VERSION = "older_version"
WARN_ROBOTS = "robots_disallow"
WARN_MANIFEST = "manifest_invalid"


class WatcherError(Exception):
    """Non-retryable watcher failure that becomes a job-summary warning."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    text: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)


class Transport(Protocol):
    def get(self, url: str, *, headers: Mapping[str, str], timeout: float) -> HttpResponse:
        """GET ``url`` and return status plus body text."""


class RequestsTransport:
    """Live HTTP transport. Used only outside offline tests."""

    def get(self, url: str, *, headers: Mapping[str, str], timeout: float) -> HttpResponse:
        response = requests.get(url, headers=dict(headers), timeout=timeout)
        return HttpResponse(
            status_code=response.status_code,
            text=response.text or "",
            url=str(response.url),
            headers={k: v for k, v in response.headers.items()},
        )


@dataclass(frozen=True)
class ParsedSyllabus:
    version: str
    download_url: str
    document_date: str | None
    link_text: str


@dataclass
class WatchResult:
    outcome: str
    summary_lines: list[str]
    warning_code: str | None = None
    parsed: ParsedSyllabus | None = None
    manifest_path: Path | None = None
    branch: str | None = None
    pr_url: str | None = None
    changed_files: list[str] = field(default_factory=list)
    exit_code: int = 0


class NetworkGuard:
    """Fail if any real TCP connection is attempted (offline tests)."""

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self._original = socket.create_connection

    def __enter__(self) -> NetworkGuard:
        guard = self

        def blocked(address, *args, **kwargs):  # noqa: ANN001
            guard.attempts.append(repr(address))
            raise RuntimeError(
                f"ISTQB watcher offline test attempted a real network connection to {address!r}"
            )

        socket.create_connection = blocked  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: object) -> None:
        socket.create_connection = self._original  # type: ignore[assignment]


class _LinkCollector(HTMLParser):
    """Collect ``(href, text)`` from anchor tags. Tolerates malformed markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._parts: list[str] = []
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        href = None
        for key, value in attrs:
            if key.lower() == "href" and value:
                href = value
                break
        if self._href is None:
            self._href = href
            self._parts = []
            self._depth = 1
        else:
            self._depth += 1

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self._href is None:
            return
        self._depth -= 1
        if self._depth > 0:
            return
        text = re.sub(r"\s+", " ", "".join(self._parts)).strip()
        self.links.append((self._href, text))
        self._href = None
        self._parts = []
        self._depth = 0


def _robots_ua_token(user_agent: str) -> str:
    # robots.txt matches the product token, not the full UA string.
    first = user_agent.strip().split()[0] if user_agent.strip() else "*"
    return first.split("/", 1)[0].lower()


def parse_robots_txt(text: str, user_agent: str) -> list[str]:
    """Return Disallow paths for ``user_agent``, falling back to ``*``."""
    ua_target = _robots_ua_token(user_agent)
    groups: list[tuple[list[str], list[str]]] = []
    agents: list[str] = []
    disallows: list[str] = []
    saw_rule = False

    def flush() -> None:
        nonlocal agents, disallows, saw_rule
        if agents:
            groups.append((agents, disallows))
        agents = []
        disallows = []
        saw_rule = False

    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            flush()
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key_l = key.strip().lower()
        value = value.strip()
        if key_l == "user-agent":
            if saw_rule:
                flush()
            agents.append(value.lower())
            continue
        if key_l == "disallow":
            if not agents:
                continue
            disallows.append(value)
            saw_rule = True
            continue
    flush()

    specific: list[str] | None = None
    wildcard: list[str] | None = None
    for group_agents, group_rules in groups:
        if ua_target in group_agents:
            specific = group_rules
            break
        if "*" in group_agents and wildcard is None:
            wildcard = group_rules
    if specific is not None:
        return specific
    return wildcard or []


def robots_allows(robots_text: str, user_agent: str, page_url: str) -> bool:
    """True when robots.txt allows fetching ``page_url`` for ``user_agent``."""
    path = urlsplit(page_url).path or "/"
    rules = parse_robots_txt(robots_text, user_agent)
    if not rules:
        return True
    blocked = False
    for rule in rules:
        if rule == "":
            # Empty Disallow means allow all for this group.
            continue
        if path.startswith(rule):
            blocked = True
    return not blocked


def parse_syllabus_page(
    html: str,
    *,
    page_url: str,
    link_pattern: re.Pattern[str] | None = None,
) -> ParsedSyllabus:
    """Extract syllabus version and download URL from page HTML."""
    pattern = link_pattern or DEFAULT_LINK_PATTERN
    collector = _LinkCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception as exc:  # noqa: BLE001 - malformed HTML becomes a layout warning
        raise WatcherError(WARN_LAYOUT, f"HTML could not be parsed: {exc}") from exc

    match_link: tuple[str, str, re.Match[str]] | None = None
    for href, text in collector.links:
        found = pattern.search(text)
        if found is not None:
            match_link = (href, text, found)
            break
    if match_link is None:
        raise WatcherError(
            WARN_LAYOUT,
            "Syllabus entry not found on the page (layout may have changed).",
        )
    href, text, found = match_link
    version = found.group("version")
    if VERSION_TRIPLE.match(version) is None:
        raise WatcherError(WARN_LAYOUT, f"Parsed version is not X.Y.Z: {version!r}")
    absolute = urljoin(page_url, href)
    document_date: str | None = None
    for _href, link_text in collector.links:
        date_match = RELEASE_NOTES_DATE.search(link_text)
        if date_match is not None:
            candidate = date_match.group("date")
            try:
                date.fromisoformat(candidate)
            except ValueError:
                continue
            document_date = candidate
            break
    return ParsedSyllabus(
        version=version,
        download_url=absolute,
        document_date=document_date,
        link_text=text,
    )


def version_tuple(version: str) -> tuple[int, int, int]:
    parts = version.split(".")
    if len(parts) != 3:
        raise WatcherError(WARN_LAYOUT, f"Version is not X.Y.Z: {version!r}")
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError as exc:
        raise WatcherError(WARN_LAYOUT, f"Version is not numeric: {version!r}") from exc


def download_id(url: str) -> str | None:
    query = parse_qs(urlsplit(url).query)
    values = query.get("download_id") or query.get("downloadId")
    if not values:
        return None
    return values[0]


def current_document(manifest: Mapping[str, object], document_id: str = DOC_ID) -> dict[str, object]:
    documents = manifest.get("documents")
    if not isinstance(documents, list):
        raise WatcherError(WARN_MANIFEST, "Manifest documents list is missing.")
    current: dict[str, object] | None = None
    for item in documents:
        if not isinstance(item, dict):
            continue
        if item.get("id") == document_id and item.get("status") == "current":
            if current is not None:
                raise WatcherError(WARN_MANIFEST, f"Multiple current rows for {document_id}.")
            current = item
    if current is None:
        raise WatcherError(WARN_MANIFEST, f"No current row for {document_id}.")
    return current


def fetch_text(
    transport: Transport,
    url: str,
    *,
    user_agent: str,
    timeout: float = TIMEOUT_S,
    retry_pause: float = RETRY_PAUSE_S,
    allow_retry: bool = True,
) -> str:
    """GET text with one retry on timeout/5xx. No retry loop on 403/429."""
    headers = {"User-Agent": user_agent, "Accept": "text/html,text/plain,*/*;q=0.8"}
    try:
        response = transport.get(url, headers=headers, timeout=timeout)
    except (requests.Timeout, TimeoutError, socket.timeout) as exc:
        if not allow_retry:
            raise WatcherError(WARN_UNREACHABLE, f"Timeout fetching {url}") from exc
        time.sleep(retry_pause)
        try:
            response = transport.get(url, headers=headers, timeout=timeout)
        except Exception as retry_exc:  # noqa: BLE001
            raise WatcherError(
                WARN_UNREACHABLE, f"Timeout/unreachable after retry for {url}"
            ) from retry_exc
    except (requests.ConnectionError, OSError) as exc:
        if not allow_retry:
            raise WatcherError(WARN_UNREACHABLE, f"Unreachable: {url}") from exc
        time.sleep(retry_pause)
        try:
            response = transport.get(url, headers=headers, timeout=timeout)
        except Exception as retry_exc:  # noqa: BLE001
            raise WatcherError(
                WARN_UNREACHABLE, f"Unreachable after retry for {url}"
            ) from retry_exc

    status = response.status_code
    if status in {403}:
        raise WatcherError(WARN_FORBIDDEN, f"HTTP 403 fetching {url}")
    if status == 429:
        raise WatcherError(WARN_RATE_LIMITED, f"HTTP 429 fetching {url}")
    if status >= 500:
        if not allow_retry:
            raise WatcherError(WARN_UNREACHABLE, f"HTTP {status} fetching {url}")
        time.sleep(retry_pause)
        try:
            response = transport.get(url, headers=headers, timeout=timeout)
        except Exception as retry_exc:  # noqa: BLE001
            raise WatcherError(
                WARN_UNREACHABLE, f"HTTP 5xx/unreachable after retry for {url}"
            ) from retry_exc
        if response.status_code >= 500 or response.status_code in {403, 429}:
            raise WatcherError(
                WARN_UNREACHABLE if response.status_code >= 500 else WARN_FORBIDDEN,
                f"HTTP {response.status_code} after retry for {url}",
            )
        if response.status_code >= 400:
            raise WatcherError(WARN_UNREACHABLE, f"HTTP {response.status_code} after retry for {url}")
        return response.text
    if status >= 400:
        raise WatcherError(WARN_UNREACHABLE, f"HTTP {status} fetching {url}")
    return response.text


def apply_new_version(
    manifest: dict[str, object],
    *,
    parsed: ParsedSyllabus,
    document_id: str = DOC_ID,
    checked_on: str | None = None,
) -> dict[str, object]:
    """Return a new manifest with the old current row superseded and a new row."""
    checked = checked_on or date.today().isoformat()
    documents = manifest.get("documents")
    if not isinstance(documents, list):
        raise WatcherError(WARN_MANIFEST, "Manifest documents list is missing.")
    updated: list[object] = []
    old_current: dict[str, object] | None = None
    for item in documents:
        if not isinstance(item, dict):
            updated.append(item)
            continue
        if item.get("id") == document_id and item.get("status") == "current":
            old_current = dict(item)
            superseded = dict(item)
            superseded["status"] = "superseded"
            superseded["lastChecked"] = checked
            updated.append(superseded)
        else:
            updated.append(dict(item) if isinstance(item, dict) else item)
    if old_current is None:
        raise WatcherError(WARN_MANIFEST, f"No current row for {document_id}.")
    new_row = dict(old_current)
    new_row["version"] = parsed.version
    new_row["versionLabel"] = f"v{parsed.version}"
    new_row["downloadUrl"] = parsed.download_url
    new_row["documentDate"] = parsed.document_date or old_current.get("documentDate")
    new_row["sha256"] = None
    new_row["sha256Source"] = "pending local hash after manual download"
    new_row["sha256Status"] = "missing"
    new_row["status"] = "current"
    new_row["lastChecked"] = checked
    # Mirror URLs are unknown for a brand-new page version until a person checks.
    new_row["mirrorDownloadUrl"] = old_current.get("mirrorDownloadUrl")
    updated.append(new_row)
    result = {"schemaVersion": manifest.get("schemaVersion", 1), "documents": updated}
    errors = validate_manifest(result)
    if errors:
        raise WatcherError(WARN_MANIFEST, "Updated manifest failed schema: " + "; ".join(errors))
    return result


def write_manifest(path: Path, data: Mapping[str, object]) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def build_pr_body(
    *,
    parsed: ParsedSyllabus,
    previous: Mapping[str, object],
    date_from_page: bool,
) -> str:
    prev_version = previous.get("version")
    prev_download = previous.get("downloadUrl")
    lines = [
        "## ISTQB CTFL syllabus version detected",
        "",
        f"- Previous manifest version: `v{prev_version}`",
        f"- New page version: `v{parsed.version}`",
        f"- Previous download URL: `{prev_download}`",
        f"- New download URL: `{parsed.download_url}`",
        f"- Link text on the page: `{parsed.link_text}`",
    ]
    if date_from_page and parsed.document_date:
        lines.append(f"- Document date from release notes link text: `{parsed.document_date}`")
    else:
        lines.append(
            "- Document date: **not shown** in release notes link text; "
            f"kept existing manifest date `{previous.get('documentDate')}`."
        )
    lines.extend(
        [
            "",
            "### Important",
            "",
            "- **The PDF was not downloaded** by this watcher.",
            "- Only `app/rag_manifest/istqb_manifest.json` was changed.",
            "",
            "### Maintainer follow-up",
            "",
            "1. Download the syllabus PDF manually into `data/private/istqb/`.",
            "2. Compute the digest locally: "
            "`python -m app.src.rag.manifest_hash <file>`.",
            "3. Paste the sha256 into the new manifest row (set `sha256Status` "
            "to `to verify` or `verified`).",
            "4. Run local ingest and review before merging.",
            "",
        ]
    )
    return "\n".join(lines)


class GitHubOps(Protocol):
    def pr_exists_for_version(self, version: str) -> bool:
        ...

    def create_manifest_pr(
        self,
        *,
        branch: str,
        title: str,
        body: str,
        manifest_path: Path,
    ) -> str | None:
        ...

    def count_recent_consecutive_failures(self, workflow_file: str) -> int:
        ...


def pr_title_for_version(version: str) -> str:
    return f"ISTQB CTFL syllabus: new version v{version} detected"


@dataclass
class ApiGitHubOps:
    """GitHub REST helpers used by the scheduled workflow (no local subprocess).

    Opening the review PR (git commit/push + ``gh pr create``) stays in the
    workflow YAML so Bandit never sees shelling out from ``app/src``.
    """

    repo: str
    token: str
    artifact_dir: Path | None = None
    api_base: str = "https://api.github.com"
    timeout: float = 20.0
    created: list[dict[str, str]] = field(default_factory=list)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": DEFAULT_USER_AGENT,
        }

    def pr_exists_for_version(self, version: str) -> bool:
        title = pr_title_for_version(version)
        url = f"{self.api_base}/repos/{self.repo}/pulls"
        try:
            response = requests.get(
                url,
                headers=self._headers(),
                params={"state": "open", "per_page": 50},
                timeout=self.timeout,
            )
        except (requests.Timeout, requests.ConnectionError, OSError):
            return False
        if response.status_code >= 400:
            return False
        try:
            items = response.json()
        except ValueError:
            return False
        if not isinstance(items, list):
            return False
        for item in items:
            if isinstance(item, dict) and item.get("title") == title:
                return True
        return False

    def create_manifest_pr(
        self,
        *,
        branch: str,
        title: str,
        body: str,
        manifest_path: Path,
    ) -> str | None:
        # Record intent and write the PR body for the workflow shell step.
        self.created.append(
            {
                "branch": branch,
                "title": title,
                "body": body,
                "manifest": str(manifest_path),
            }
        )
        if self.artifact_dir is not None:
            self.artifact_dir.mkdir(parents=True, exist_ok=True)
            (self.artifact_dir / "pr-title.txt").write_text(title + "\n", encoding="utf-8")
            (self.artifact_dir / "pr-body.md").write_text(body, encoding="utf-8")
            (self.artifact_dir / "pr-branch.txt").write_text(branch + "\n", encoding="utf-8")
        return None

    def count_recent_consecutive_failures(self, workflow_file: str) -> int:
        url = (
            f"{self.api_base}/repos/{self.repo}/actions/workflows/"
            f"{workflow_file}/runs"
        )
        try:
            response = requests.get(
                url,
                headers=self._headers(),
                params={"per_page": 5},
                timeout=self.timeout,
            )
        except (requests.Timeout, requests.ConnectionError, OSError):
            return 0
        if response.status_code >= 400:
            return 0
        try:
            payload = response.json()
        except ValueError:
            return 0
        items = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return 0
        count = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("status") != "completed":
                continue
            if item.get("conclusion") == "failure":
                count += 1
            else:
                break
        return count


@dataclass
class NullGitHubOps:
    """No-op GitHub ops for offline tests."""

    existing_versions: set[str] = field(default_factory=set)
    consecutive_failures: int = 0
    created: list[dict[str, str]] = field(default_factory=list)

    def pr_exists_for_version(self, version: str) -> bool:
        return version in self.existing_versions

    def create_manifest_pr(
        self,
        *,
        branch: str,
        title: str,
        body: str,
        manifest_path: Path,
    ) -> str | None:
        self.created.append(
            {
                "branch": branch,
                "title": title,
                "body": body,
                "manifest": str(manifest_path),
            }
        )
        return f"https://example.local/pr/{branch}"

    def count_recent_consecutive_failures(self, workflow_file: str) -> int:
        return self.consecutive_failures


def robots_url_for(page_url: str) -> str:
    parts = urlsplit(page_url)
    return f"{parts.scheme}://{parts.netloc}/robots.txt"


def run_watch(
    *,
    repo_root: Path,
    transport: Transport,
    github: GitHubOps,
    manifest_path: Path | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    link_pattern: re.Pattern[str] | None = None,
    timeout: float = TIMEOUT_S,
    retry_pause: float = RETRY_PAUSE_S,
    open_pr: bool = True,
    workflow_file: str = "istqb-version-watch.yml",
    checked_on: str | None = None,
    summary_path: Path | None = None,
) -> WatchResult:
    """Run one page check. Never downloads a PDF."""
    path = manifest_path or repo_manifest_path(repo_root)
    data, errors = load_manifest(path)
    if errors or data is None:
        return _warning(
            WARN_MANIFEST,
            "Committed manifest is invalid: " + "; ".join(errors),
            summary_path=summary_path,
            consecutive=github.count_recent_consecutive_failures(workflow_file),
        )
    current = current_document(data)
    page_url = current.get("pageUrl")
    if not isinstance(page_url, str) or not page_url:
        return _warning(
            WARN_MANIFEST,
            "Current CTFL row is missing pageUrl.",
            summary_path=summary_path,
        )

    try:
        robots_text = fetch_text(
            transport,
            robots_url_for(page_url),
            user_agent=user_agent,
            timeout=timeout,
            retry_pause=retry_pause,
        )
    except WatcherError as exc:
        return _from_watcher_error(
            exc,
            summary_path=summary_path,
            consecutive=github.count_recent_consecutive_failures(workflow_file),
        )

    if not robots_allows(robots_text, user_agent, page_url):
        return _warning(
            WARN_ROBOTS,
            f"robots.txt disallows fetching the CTFL page ({page_url}). Stopping.",
            summary_path=summary_path,
        )

    try:
        html = fetch_text(
            transport,
            page_url,
            user_agent=user_agent,
            timeout=timeout,
            retry_pause=retry_pause,
        )
        parsed = parse_syllabus_page(html, page_url=page_url, link_pattern=link_pattern)
    except WatcherError as exc:
        return _from_watcher_error(
            exc,
            summary_path=summary_path,
            consecutive=github.count_recent_consecutive_failures(workflow_file),
        )

    current_version = str(current.get("version") or "")
    try:
        parsed_tuple = version_tuple(parsed.version)
        current_tuple = version_tuple(current_version)
    except WatcherError as exc:
        return _from_watcher_error(exc, summary_path=summary_path)

    if parsed_tuple < current_tuple:
        return _warning(
            WARN_OLDER_VERSION,
            (
                f"Parsed version v{parsed.version} is lower than manifest "
                f"current v{current_version}. Treating as a layout/parsing problem."
            ),
            summary_path=summary_path,
            parsed=parsed,
        )

    if parsed_tuple == current_tuple:
        old_id = download_id(str(current.get("downloadUrl") or ""))
        new_id = download_id(parsed.download_url)
        lines = [
            "## ISTQB CTFL version watch",
            "",
            f"No change: page still lists **v{parsed.version}** "
            f"(matches manifest current).",
        ]
        outcome = OUTCOME_NO_CHANGE
        if old_id != new_id or str(current.get("downloadUrl")) != parsed.download_url:
            outcome = OUTCOME_LINK_CHANGED
            lines.extend(
                [
                    "",
                    "Download link changed while the version stayed the same:",
                    f"- previous: `{current.get('downloadUrl')}`",
                    f"- page now: `{parsed.download_url}`",
                    "",
                    "Manifest left unchanged (job summary note only).",
                ]
            )
        _write_summary(summary_path, lines)
        return WatchResult(outcome=outcome, summary_lines=lines, parsed=parsed, exit_code=0)

    # Strictly higher version.
    if github.pr_exists_for_version(parsed.version):
        lines = [
            "## ISTQB CTFL version watch",
            "",
            f"New version **v{parsed.version}** is already covered by an open PR. "
            "No further changes.",
        ]
        _write_summary(summary_path, lines)
        return WatchResult(
            outcome=OUTCOME_PR_EXISTS,
            summary_lines=lines,
            parsed=parsed,
            exit_code=0,
        )

    date_from_page = parsed.document_date is not None
    updated = apply_new_version(
        data,
        parsed=parsed,
        checked_on=checked_on,
    )
    write_manifest(path, updated)
    branch = f"bot/istqb-manifest-{parsed.version}"
    title = f"ISTQB CTFL syllabus: new version v{parsed.version} detected"
    body = build_pr_body(parsed=parsed, previous=current, date_from_page=date_from_page)
    pr_url = None
    if open_pr:
        pr_url = github.create_manifest_pr(
            branch=branch,
            title=title,
            body=body,
            manifest_path=path,
        )
    lines = [
        "## ISTQB CTFL version watch",
        "",
        f"New version detected: **v{parsed.version}** "
        f"(was v{current_version}).",
        f"- Manifest updated: `{path.relative_to(repo_root).as_posix()}`",
        f"- Branch: `{branch}`",
        f"- PDF downloaded: **no**",
    ]
    if pr_url:
        lines.append(f"- Pull request: {pr_url}")
    if not date_from_page:
        lines.append(
            "- Document date was not present in release notes link text; "
            "existing date was kept and flagged in the PR body."
        )
    _write_summary(summary_path, lines)
    return WatchResult(
        outcome=OUTCOME_NEW_VERSION,
        summary_lines=lines,
        parsed=parsed,
        manifest_path=path,
        branch=branch,
        pr_url=pr_url,
        changed_files=[path.relative_to(repo_root).as_posix()],
        exit_code=0,
    )


def _from_watcher_error(
    exc: WatcherError,
    *,
    summary_path: Path | None,
    consecutive: int = 0,
    parsed: ParsedSyllabus | None = None,
) -> WatchResult:
    return _warning(
        exc.code,
        exc.message,
        summary_path=summary_path,
        consecutive=consecutive,
        parsed=parsed,
    )


def _warning(
    code: str,
    message: str,
    *,
    summary_path: Path | None,
    consecutive: int = 0,
    parsed: ParsedSyllabus | None = None,
) -> WatchResult:
    lines = [
        "## ISTQB CTFL version watch",
        "",
        f"**Warning** (`{code}`): {message}",
        "",
        "No issue opened. Manifest unchanged. No pull request opened.",
    ]
    if consecutive >= CONSECUTIVE_FAILURE_THRESHOLD and code in {
        WARN_UNREACHABLE,
        WARN_FORBIDDEN,
        WARN_RATE_LIMITED,
    }:
        lines.extend(
            [
                "",
                f"Note: at least **{consecutive}** consecutive failed runs "
                f"were recorded for this workflow (threshold "
                f"{CONSECUTIVE_FAILURE_THRESHOLD}).",
            ]
        )
    _write_summary(summary_path, lines)
    return WatchResult(
        outcome=OUTCOME_WARNING,
        summary_lines=lines,
        warning_code=code,
        parsed=parsed,
        exit_code=0,
    )


def _write_summary(path: Path | None, lines: Sequence[str]) -> None:
    text = "\n".join(lines) + "\n"
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.src.rag.istqb_watcher")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root (default: three parents above this file).",
    )
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    parser.add_argument(
        "--link-pattern",
        default=None,
        help="Override syllabus link-text regex (must include named group 'version').",
    )
    parser.add_argument("--timeout", type=float, default=TIMEOUT_S)
    parser.add_argument("--retry-pause", type=float, default=RETRY_PAUSE_S)
    parser.add_argument(
        "--summary",
        type=Path,
        default=None,
        help="Append a Markdown job summary (GitHub Actions: $GITHUB_STEP_SUMMARY).",
    )
    parser.add_argument(
        "--no-pr",
        action="store_true",
        help="Update the local manifest on new version but leave PR opening to the workflow.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not request a PR (offline / local check).",
    )
    parser.add_argument(
        "--artifact-dir",
        type=Path,
        default=None,
        help="Write pr-title.txt / pr-body.md / pr-branch.txt for the workflow.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Write the machine-readable outcome JSON to this path as well as stdout.",
    )
    parser.add_argument(
        "--checked-on",
        default=None,
        help="Override lastChecked date (YYYY-MM-DD) for deterministic tests.",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root
    if repo_root is None:
        repo_root = Path(__file__).resolve().parents[3]
    pattern = DEFAULT_LINK_PATTERN
    if args.link_pattern:
        pattern = re.compile(args.link_pattern, re.IGNORECASE)

    artifact_dir = args.artifact_dir
    github: GitHubOps
    offline = (
        args.dry_run
        or os.getenv("QAP_ISTQB_WATCH_OFFLINE") == "1"
    )
    token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    repo = (os.getenv("GITHUB_REPOSITORY") or "").strip()
    if offline or not token or not repo:
        github = NullGitHubOps()
    else:
        github = ApiGitHubOps(repo=repo, token=token, artifact_dir=artifact_dir)

    summary = args.summary
    if summary is None:
        env_summary = (os.getenv("GITHUB_STEP_SUMMARY") or "").strip()
        if env_summary:
            summary = Path(env_summary)

    # ``open_pr`` records PR metadata / artifact files; the workflow pushes
    # the branch and calls ``gh pr create``. ``--no-pr`` still updates the
    # manifest when a new version is found.
    result = run_watch(
        repo_root=repo_root,
        transport=RequestsTransport(),
        github=github,
        manifest_path=args.manifest,
        user_agent=args.user_agent,
        link_pattern=pattern,
        timeout=args.timeout,
        retry_pause=args.retry_pause,
        open_pr=not args.dry_run,
        checked_on=args.checked_on,
        summary_path=summary,
    )
    payload = {
        "outcome": result.outcome,
        "warning_code": result.warning_code,
        "branch": result.branch,
        "pr_url": result.pr_url,
        "pr_title": pr_title_for_version(result.parsed.version) if result.parsed else None,
        "changed_files": result.changed_files,
        "parsed_version": result.parsed.version if result.parsed else None,
        "parsed_download_url": result.parsed.download_url if result.parsed else None,
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    encoded = json.dumps(payload)
    sys.stdout.write(encoded + "\n")
    if args.json_out is not None:
        args.json_out.write_text(encoded + "\n", encoding="utf-8")
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
