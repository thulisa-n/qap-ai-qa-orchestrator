"""Offline checks for RAG ingest/loader/chunker hardening.

These tests do not import ``app.src.rag``. They drive the chunker CLI,
ingest CLI, and offline harness over subprocesses.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PETPAL = REPO_ROOT / "app" / "rag_samples" / "petpal"
BOOKNOOK = REPO_ROOT / "app" / "rag_samples" / "booknook"


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def _run_module(module: str, args: list[str], *, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        input=stdin,
        cwd=REPO_ROOT,
        env=_env(),
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )


def _run_harness(payload: dict) -> subprocess.CompletedProcess[str]:
    return _run_module("app.src.rag.offline_harness", [], stdin=json.dumps(payload))


def _run_chunker(payload: dict) -> subprocess.CompletedProcess[str]:
    return _run_module("app.src.rag.chunker", [], stdin=json.dumps(payload))


def _pdf_bytes(pages: list[list[str]]) -> bytes:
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


def _copy_samples(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for source, relative in (
        (PETPAL / "requirements.md", "app/rag_samples/petpal/requirements.md"),
        (PETPAL / "test-plan.md", "app/rag_samples/petpal/test-plan.md"),
        (PETPAL / "bugs.md", "app/rag_samples/petpal/bugs.md"),
        (BOOKNOOK / "requirements.md", "app/rag_samples/booknook/requirements.md"),
    ):
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    return root


def test_loader_rejects_symlink_sample(tmp_path: Path):
    root = _copy_samples(tmp_path)
    target = root / "app" / "rag_samples" / "petpal" / "requirements.md"
    backup = target.with_suffix(".md.real")
    shutil.move(target, backup)
    target.symlink_to(backup)
    result = _run_harness({"mode": "loader_symlink_reject", "repo_root": str(root)})
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "symlink" in payload["error"].lower()


def test_loader_walk_skips_symlinks(tmp_path: Path):
    root = tmp_path / "tree"
    keep = root / "keep"
    keep.mkdir(parents=True)
    (keep / "notes.md").write_text("# Keep\n\nBody.\n", encoding="utf-8")
    linked = tmp_path / "outside.md"
    linked.write_text("# Outside\n", encoding="utf-8")
    (keep / "link.md").symlink_to(linked)
    nested = root / "nested-link"
    nested.symlink_to(keep)
    result = _run_harness({"mode": "loader_walk_skips_symlinks", "root": str(root)})
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["paths"] == ["keep/notes.md"]


def test_chunker_cli_rejects_oversized_text():
    text = "# Huge\n\n" + ("x" * 1_000_100)
    result = _run_chunker(
        {
            "mode": "text",
            "text": text,
            "metadata": {
                "tenant_id": "default",
                "doc_id": "fixture",
                "source_name": "Fixture",
                "source_version": "v1",
                "source_date": "2026-11-02",
            },
        }
    )
    assert result.returncode != 0
    assert "exceeds limit" in result.stderr


def test_chunker_cli_rejects_oversized_stdin(tmp_path: Path):
    # Build a JSON payload larger than MAX_CLI_STDIN_BYTES without embedding it in
    # this test process's argv; write to a pipe via stdin from a temp file.
    oversized = tmp_path / "stdin.json"
    # 2_000_001 bytes of payload body after a tiny JSON prefix pushes past the cap.
    prefix = b'{"mode":"text","text":"'
    suffix = b'","metadata":{"tenant_id":"default","doc_id":"x","source_name":"x","source_version":"v1","source_date":"2026-01-01"}}'
    filler_len = 2_000_001 - len(prefix) - len(suffix) + 10
    oversized.write_bytes(prefix + (b"a" * filler_len) + suffix)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.chunker"],
        stdin=oversized.open("rb"),
        cwd=REPO_ROOT,
        env=_env(),
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode != 0
    assert b"stdin exceeds limit" in proc.stderr


def test_chunker_limit_guards_via_harness():
    result = _run_harness(
        {
            "mode": "chunker_limits",
            "max_source_chars": 40,
            "text": "# Title\n\n" + ("word " * 40),
            "metadata": {
                "tenant_id": "default",
                "doc_id": "fixture",
                "source_name": "Fixture",
                "source_version": "v1",
                "source_date": "2026-11-02",
            },
        }
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "exceeds limit" in payload["error"]


def test_pdf_extract_rejects_symlink(tmp_path: Path):
    real = tmp_path / "real.pdf"
    real.write_bytes(_pdf_bytes([["1 Title", "A short page."]]))
    link = tmp_path / "link.pdf"
    link.symlink_to(real)
    result = _run_harness({"mode": "pdf_limits", "file": str(link)})
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "symlink" in payload["error"].lower()


def test_pdf_extract_rejects_oversized_file(tmp_path: Path):
    path = tmp_path / "big.pdf"
    path.write_bytes(_pdf_bytes([["1 Title", "A short page."]]) + (b"0" * 2000))
    result = _run_harness(
        {
            "mode": "pdf_limits",
            "file": str(path),
            "max_pdf_bytes": 500,
        }
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "size limit" in payload["error"]


def test_pdf_extract_rejects_too_many_pages(tmp_path: Path):
    pages = [[f"Page {index} text"] for index in range(1, 6)]
    path = tmp_path / "pages.pdf"
    path.write_bytes(_pdf_bytes(pages))
    result = _run_harness(
        {
            "mode": "pdf_limits",
            "file": str(path),
            "max_pdf_pages": 3,
        }
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "page limit" in payload["error"]


def test_pdf_extract_rejects_too_many_characters(tmp_path: Path):
    path = tmp_path / "chars.pdf"
    path.write_bytes(_pdf_bytes([["1 Title", "ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 20]]))
    result = _run_harness(
        {
            "mode": "pdf_limits",
            "file": str(path),
            "max_pdf_chars": 50,
        }
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "character limit" in payload["error"]


def test_ingest_rejects_symlink(tmp_path: Path):
    root = tmp_path / "repo"
    owner = root / "data" / "private" / "owner"
    owner.mkdir(parents=True)
    real = owner / "notes.md"
    real.write_text("# Notes\n\n## REQ-1 Item\n\nBody text for the record.\n", encoding="utf-8")
    link = owner / "alias.md"
    link.symlink_to(real)
    result = _run_module(
        "app.src.rag.ingest_local",
        [str(link), "--repo-root", str(root), "--licence-class", "owner_private"],
    )
    assert result.returncode != 0
    assert "symlink" in result.stderr.lower()
