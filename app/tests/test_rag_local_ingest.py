"""Offline checks for local PDF extraction and the ingest command.

PDFs are built in ``tmp_path`` from synthetic text. Nothing under
``data/private/`` is committed. These tests do not import the RAG package.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_METADATA_FIELDS = (
    "tenant_id",
    "doc_id",
    "source_name",
    "source_version",
    "source_date",
    "section_id",
    "section_title",
    "heading_path",
    "page",
    "record_id",
    "licence_class",
    "copyright_holder",
    "source_file_hash",
    "char_start",
    "char_end",
    "content_hash",
)

_PAGE_ONE = [
    "4 Studio windows",
    "4.2 Studio window checks",
    "The window note stays on page one.",
    "1. The studio opens at nine.",
]
_PAGE_TWO = [
    "FL-4.2.2 Whole record stays together",
    "MARKER-ALPHA stays with the record id.",
    "MARKER-BETA stays with the record id.",
    "4.3 Other studio notes",
    "DIFFERENT-NOTE stays in its own section.",
]


def _run(module: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )


def _pdf_bytes(pages: list[list[str]]) -> bytes:
    """Minimal PDF with one text line per item. Synthetic bytes only."""
    next_num = 4
    page_nums: list[int] = []
    content_and_pages: list[tuple[int, int, bytes]] = []
    for lines in pages:
        content_num = next_num
        page_num = next_num + 1
        next_num += 2
        parts = ["BT", "/F1 12 Tf"]
        first = True
        for line in lines:
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            if first:
                parts.append("72 720 Td")
                first = False
            else:
                parts.append("0 -18 Td")
            parts.append(f"({escaped}) Tj")
        parts.append("ET")
        content_and_pages.append((content_num, page_num, "\n".join(parts).encode("latin-1")))
        page_nums.append(page_num)

    def render(num: int, body: bytes) -> bytes:
        return f"{num} 0 obj\n".encode() + body + b"\nendobj\n"

    chunks = [b"%PDF-1.4\n"]
    offsets = [0]

    def add(num: int, body: bytes) -> None:
        offsets.append(sum(len(chunk) for chunk in chunks))
        chunks.append(render(num, body))

    kids = " ".join(f"{num} 0 R" for num in page_nums)
    add(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    add(2, f"<< /Type /Pages /Kids [{kids}] /Count {len(page_nums)} >>".encode())
    add(3, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for content_num, page_num, stream in content_and_pages:
        add(content_num, b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
        add(
            page_num,
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Contents {content_num} 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
            ).encode(),
        )
    count = next_num - 1
    xref_pos = sum(len(chunk) for chunk in chunks)
    xref = [f"xref\n0 {count + 1}\n", "0000000000 65535 f \n"]
    for number in range(1, count + 1):
        xref.append(f"{offsets[number]:010d} 00000 n \n")
    trailer = f"trailer\n<< /Size {count + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    chunks.append("".join(xref).encode())
    chunks.append(trailer.encode())
    return b"".join(chunks)


def _private_tree(tmp_path: Path) -> Path:
    (tmp_path / "data" / "private" / "istqb").mkdir(parents=True)
    (tmp_path / "data" / "private" / "owner").mkdir(parents=True)
    return tmp_path


def _write_pdf(path: Path, pages: list[list[str]]) -> str:
    data = _pdf_bytes(pages)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _document(**overrides: object) -> dict:
    document = {
        "id": "ctfl",
        "sourceName": "ISTQB Certified Tester Foundation Level Syllabus",
        "version": "4.0.1",
        "versionLabel": "v4.0.1",
        "documentDate": "2024-09-15",
        "pageUrl": "https://istqb.org/certifications/certified-tester-foundation-level-ctfl-v4-0/",
        "downloadUrl": "https://istqb.org/?sdm_process_download=1&download_id=3345",
        "mirrorPageUrl": "https://sastqb.org.za/istqb-certification/istqb-ctfl-foundation/",
        "mirrorDownloadUrl": "https://sastqb.org.za/wp-content/uploads/2026/05/ISTQB_CTFL_Syllabus_v4.0.1-1.pdf",
        "sha256": "ab" * 32,
        "sha256Source": "computed locally from the istqb.org download on 2026-12-13",
        "sha256Status": "to verify",
        "status": "current",
        "lastChecked": "2026-12-13",
        "licenceClass": "licensed_reference",
    }
    document.update(overrides)
    return document


def _write_manifest(path: Path, documents: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schemaVersion": 1, "documents": documents}, indent=2) + "\n",
        encoding="utf-8",
    )


def _ingest(tmp_path: Path, source: Path, manifest: Path | None, jsonl: Path | None, *extra: str):
    args = [str(source), "--repo-root", str(tmp_path)]
    if manifest is not None:
        args.extend(["--manifest", str(manifest)])
    if jsonl is not None:
        args.extend(["--jsonl", str(jsonl)])
    args.extend(extra)
    return _run("app.src.rag.ingest_local", args)


def _chunks_by_record(payload: dict) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for chunk in payload["chunks"]:
        record_id = chunk["metadata"]["record_id"]
        if record_id:
            found[record_id] = chunk["metadata"]
    return found


def _jsonl_by_record(path: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        record_id = item["metadata"]["record_id"]
        if record_id:
            found[record_id] = item
    return found


def test_manifest_hash_prints_the_sha256_of_a_local_file(tmp_path: Path):
    target = tmp_path / "empty.bin"
    target.write_bytes(b"")
    result = _run("app.src.rag.manifest_hash", [str(target)])
    assert result.returncode == 0, result.stderr
    assert result.stdout == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855\n"
    missing = _run("app.src.rag.manifest_hash", [str(tmp_path / "absent.bin")])
    assert missing.returncode == 1
    usage = _run("app.src.rag.manifest_hash", [])
    assert usage.returncode == 2


def test_pdf_ingest_keeps_pages_headings_and_whole_records(tmp_path: Path):
    root = _private_tree(tmp_path)
    pdf = root / "data" / "private" / "istqb" / "sample.pdf"
    digest = _write_pdf(pdf, [_PAGE_ONE, _PAGE_TWO])
    manifest = tmp_path / "manifest.json"
    _write_manifest(manifest, [_document(sha256=digest, sha256Status="to verify")])
    jsonl = root / "data" / "private" / "index" / "sample.jsonl"

    result = _ingest(root, pdf, manifest, jsonl)
    assert result.returncode == 0, result.stderr
    assert "MARKER-ALPHA" not in result.stdout
    payload = json.loads(result.stdout)
    assert payload["status"] == "ingested"
    assert payload["outcome"] == "match"
    assert payload["sha256_status"] == "to verify"
    assert "to verify" in payload["message"]
    assert "your machine" in payload["message"]
    assert payload["local_sha256"] == digest
    assert payload["source_file_hash"] == digest
    assert payload["tenant_id"] == "istqb-reference"
    assert payload["doc_id"] == "ctfl-4.0.1"
    assert payload["source_name"] == "ISTQB Certified Tester Foundation Level Syllabus"
    assert payload["source_version"] == "v4.0.1"
    assert payload["source_date"] == "2024-09-15"
    assert payload["licence_class"] == "licensed_reference"
    assert payload["copyright_holder"] == "ISTQB"
    assert payload["page_count"] == 2
    assert payload["records"] == ["FL-4.2.2"]
    assert payload["chunk_count"] == len(payload["chunks"])

    records = _chunks_by_record(payload)
    assert set(records) == {"FL-4.2.2"}
    record = records["FL-4.2.2"]
    assert tuple(record) == _METADATA_FIELDS
    assert record["page"] == 2
    assert record["section_id"] == "4.2"
    assert record["section_title"] == "Studio window checks"
    assert record["heading_path"] == (
        "4 Studio windows > 4.2 Studio window checks > FL-4.2.2 Whole record stays together"
    )
    assert record["licence_class"] == "licensed_reference"

    sections = [chunk["metadata"] for chunk in payload["chunks"] if not chunk["metadata"]["record_id"]]
    prose = next(item for item in sections if item["section_id"] == "4.2")
    other = next(item for item in sections if item["section_id"] == "4.3")
    assert prose["page"] == 1
    assert prose["section_title"] == "Studio window checks"
    assert other["page"] == 2
    assert other["section_title"] == "Other studio notes"
    assert all(item["section_id"] != "1" for item in sections)

    stored = _jsonl_by_record(jsonl)
    body = stored["FL-4.2.2"]["page_content"]
    assert "FL-4.2.2" in body
    assert "MARKER-ALPHA stays with the record id." in body
    assert "MARKER-BETA stays with the record id." in body
    assert "DIFFERENT-NOTE" not in body
    assert hashlib.sha256(body.encode("utf-8")).hexdigest() == stored["FL-4.2.2"]["metadata"]["content_hash"]
    prose_body = next(
        json.loads(line)["page_content"]
        for line in jsonl.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["metadata"]["section_id"] == "4.2" and not json.loads(line)["metadata"]["record_id"]
    )
    assert "The studio opens at nine." in prose_body
    assert "The window note stays on page one." in prose_body


def test_null_manifest_sha256_ingests_and_prints_the_local_digest(tmp_path: Path):
    root = _private_tree(tmp_path)
    pdf = root / "data" / "private" / "istqb" / "sample.pdf"
    digest = _write_pdf(pdf, [_PAGE_ONE, _PAGE_TWO])
    manifest = tmp_path / "manifest.json"
    _write_manifest(manifest, [_document(sha256=None, sha256Status="missing")])
    jsonl = root / "data" / "private" / "index" / "null.jsonl"

    result = _ingest(root, pdf, manifest, jsonl)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["outcome"] == "null"
    assert payload["sha256_status"] == "missing"
    assert payload["local_sha256"] == digest
    assert digest in payload["message"]
    assert "pull request" in payload["message"]
    assert payload["chunk_count"] >= 1
    assert payload["source_version"] == "v4.0.1"
    assert jsonl.is_file()


def test_sha256_mismatch_refuses_without_writing_chunks(tmp_path: Path):
    root = _private_tree(tmp_path)
    pdf = root / "data" / "private" / "istqb" / "sample.pdf"
    _write_pdf(pdf, [_PAGE_ONE, _PAGE_TWO])
    manifest = tmp_path / "manifest.json"
    _write_manifest(manifest, [_document(sha256="a" * 64, sha256Status="verified")])
    jsonl = root / "data" / "private" / "index" / "refused.jsonl"

    result = _ingest(root, pdf, manifest, jsonl)
    assert result.returncode != 0
    assert "does not match any listed manifest version" in result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "refused"
    assert "does not match any listed manifest version" in payload["message"]
    assert "MARKER-ALPHA" not in result.stdout
    assert "MARKER-ALPHA" not in result.stderr
    assert not jsonl.exists()
    assert "chunks" not in payload


def test_matching_hash_wins_over_a_null_sibling_row(tmp_path: Path):
    root = _private_tree(tmp_path)
    pdf = root / "data" / "private" / "istqb" / "sample.pdf"
    digest = _write_pdf(pdf, [["4.2 Studio window checks", "A short studio note."]])
    manifest = tmp_path / "manifest.json"
    _write_manifest(
        manifest,
        [
            _document(sha256=digest, sha256Status="verified", status="superseded"),
            _document(
                version="4.0.2",
                versionLabel="v4.0.2",
                sha256=None,
                sha256Status="missing",
                status="current",
            ),
        ],
    )
    result = _ingest(root, pdf, manifest, None)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["outcome"] == "match"
    assert payload["source_version"] == "v4.0.1"
    assert payload["doc_id"] == "ctfl-4.0.1"
    assert "to verify" not in payload["message"]


def test_several_null_rows_are_refused(tmp_path: Path):
    root = _private_tree(tmp_path)
    pdf = root / "data" / "private" / "istqb" / "sample.pdf"
    _write_pdf(pdf, [["4.2 Studio window checks", "A short studio note."]])
    manifest = tmp_path / "manifest.json"
    _write_manifest(
        manifest,
        [
            _document(id="ctfl", sha256=None, sha256Status="missing", status="current"),
            _document(
                id="other",
                version="1.0.0",
                versionLabel="v1.0.0",
                sha256=None,
                sha256Status="missing",
                status="current",
            ),
        ],
    )
    result = _ingest(root, pdf, manifest, None)
    assert result.returncode != 0
    assert "null for more than one row" in result.stderr


def test_owner_private_markdown_and_pdf_skip_the_manifest(tmp_path: Path):
    root = _private_tree(tmp_path)
    notes = root / "data" / "private" / "owner" / "notes.md"
    notes.write_text(
        "# Studio notebook\n\n## Windows\n\n### REQ-NOTE-01 Morning open\n\n"
        "The studio opens when the first pet arrives.\n"
        "The second line stays with the record.\n",
        encoding="utf-8",
    )
    os.utime(notes, (1_700_000_000, 1_700_000_000))
    jsonl = root / "data" / "private" / "index" / "notes.jsonl"
    result = _ingest(root, notes, None, jsonl)
    assert result.returncode == 0, result.stderr
    assert "ISTQB" not in result.stdout
    payload = json.loads(result.stdout)
    assert payload["outcome"] == "owner"
    assert payload["licence_class"] == "owner_private"
    assert payload["tenant_id"] == "owner-notes"
    assert payload["doc_id"] == "owner-notes"
    assert payload["source_name"] == "notes"
    assert payload["source_version"] == "local"
    assert payload["source_date"] == "2023-11-14"
    assert payload["copyright_holder"] == ""
    assert payload["sha256_status"] is None
    assert payload["page_count"] is None
    record = _jsonl_by_record(jsonl)["REQ-NOTE-01"]
    assert record["metadata"]["page"] == ""
    assert record["metadata"]["licence_class"] == "owner_private"
    assert "The studio opens when the first pet arrives." in record["page_content"]
    assert "The second line stays with the record." in record["page_content"]
    assert sum(1 for line in jsonl.read_text(encoding="utf-8").splitlines() if '"REQ-NOTE-01"' in line) == 1

    owner_pdf = root / "data" / "private" / "owner" / "care.pdf"
    _write_pdf(owner_pdf, [["2 Care notes", "REQ-CARE-02 Water bowl", "MARKER-WATER stays on page one."]])
    pdf_jsonl = root / "data" / "private" / "index" / "care.jsonl"
    pdf_result = _ingest(root, owner_pdf, None, pdf_jsonl)
    assert pdf_result.returncode == 0, pdf_result.stderr
    pdf_payload = json.loads(pdf_result.stdout)
    assert pdf_payload["licence_class"] == "owner_private"
    assert pdf_payload["page_count"] == 1
    care = _chunks_by_record(pdf_payload)["REQ-CARE-02"]
    assert care["page"] == 1
    assert care["section_id"] == "2"
    assert care["section_title"] == "Care notes"
    water = _jsonl_by_record(pdf_jsonl)["REQ-CARE-02"]["page_content"]
    assert "MARKER-WATER stays on page one." in water


def test_ingest_refuses_paths_outside_data_private(tmp_path: Path):
    root = _private_tree(tmp_path)
    outside = tmp_path / "notes.md"
    outside.write_text("# Outside\n\nA note that must not be ingested.\n", encoding="utf-8")
    result = _ingest(root, outside, None, None, "--licence-class", "owner_private")
    assert result.returncode != 0
    assert "outside data/private" in result.stderr

    pdf = root / "data" / "private" / "owner" / "notes.pdf"
    _write_pdf(pdf, [["2 Care notes", "A short owner note."]])
    escaped = tmp_path / "chunks.jsonl"
    refused = _ingest(root, pdf, None, escaped)
    assert refused.returncode != 0
    assert "JSONL output must stay under data/private" in refused.stderr
    assert not escaped.exists()


def test_data_private_is_not_tracked_by_git():
    result = subprocess.run(
        ["git", "ls-files", "data/private/"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
