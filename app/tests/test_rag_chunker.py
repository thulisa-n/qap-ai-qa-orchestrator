"""Offline checks for the synthetic corpora and the Markdown chunker.

The import guard forbids this file from importing ``app.src.rag`` or
LangChain. The tests run ``python -m app.src.rag.chunker`` instead, and they
fail if those packages are not installed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PETPAL = REPO_ROOT / "app" / "rag_samples" / "petpal"
BOOKNOOK = REPO_ROOT / "app" / "rag_samples" / "booknook"

_FENCE_OPEN = re.compile(r"^( {0,3})(`{3,}|~{3,})")
_TABLE_DELIMITER = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
_RECORD_HEADING = re.compile(
    r"^(#{1,6})[ \t]+((?:REQ|TC|BUG|FL)-[A-Z0-9]+(?:[.-][A-Z0-9]+)*)\b"
)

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


def _run_chunker(payload: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "app.src.rag.chunker"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=REPO_ROOT,
        env=env,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _chunk_text(text: str, **metadata: str) -> dict:
    base = {
        "tenant_id": "default",
        "doc_id": "fixture",
        "source_name": "Fixture",
        "source_version": "v1",
        "source_date": "2026-11-02",
        "licence_class": "synthetic",
        "copyright_holder": "",
    }
    base.update(metadata)
    return _run_chunker({"mode": "text", "text": text, "metadata": base})


def _samples() -> dict:
    return _run_chunker({"mode": "samples", "repo_root": str(REPO_ROOT)})


def _assert_offsets(source: str, chunks: list[dict]) -> None:
    for chunk in chunks:
        meta = chunk["metadata"]
        start = meta["char_start"]
        end = meta["char_end"]
        assert source[start:end] == chunk["text"]
        digest = hashlib.sha256(chunk["text"].encode("utf-8")).hexdigest()
        assert meta["content_hash"] == digest
        assert meta["char_start"] < meta["char_end"]


def _line_spans(text: str) -> list[tuple[int, int, str]]:
    spans = []
    offset = 0
    for line in text.splitlines(keepends=True):
        newline = len(line) - len(line.rstrip("\n"))
        body = line[:-newline] if newline else line
        spans.append((offset, offset + len(line), body))
        offset += len(line)
    return spans


def _fence_spans(text: str) -> list[tuple[int, int]]:
    lines = _line_spans(text)
    spans = []
    index = 0
    while index < len(lines):
        start, _end, body = lines[index]
        opened = _FENCE_OPEN.match(body)
        if opened is None:
            index += 1
            continue
        fence = opened.group(2)
        closing = index + 1
        while closing < len(lines):
            marker = re.match(r"^(?: {0,3})(`{3,}|~{3,})\s*$", lines[closing][2])
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                spans.append((start, lines[closing][1]))
                index = closing + 1
                break
            closing += 1
        else:
            spans.append((start, len(text)))
            break
    return spans


def _table_spans(text: str) -> list[tuple[int, int]]:
    fences = _fence_spans(text)
    lines = _line_spans(text)
    spans = []
    index = 0
    while index < len(lines):
        start, end, body = lines[index]
        if any(a <= start < b for a, b in fences) or _TABLE_DELIMITER.match(body) is None:
            index += 1
            continue
        table_start = start
        if index > 0 and "|" in lines[index - 1][2] and _TABLE_DELIMITER.match(lines[index - 1][2]) is None:
            table_start = lines[index - 1][0]
        table_end = end
        closing = index + 1
        while closing < len(lines) and "|" in lines[closing][2]:
            if any(a <= lines[closing][0] < b for a, b in fences):
                break
            table_end = lines[closing][1]
            closing += 1
        spans.append((table_start, table_end))
        index = closing
    return spans


def _record_spans(text: str) -> list[tuple[int, int, str]]:
    """Heading that starts with a record id, through the next same-or-higher heading."""
    lines = _line_spans(text)
    in_fence = False
    fence = ""
    headings: list[tuple[int, int, int, str]] = []
    for start, _end, body in lines:
        if not in_fence:
            opened = _FENCE_OPEN.match(body)
            if opened and opened.group(2).count(opened.group(2)[0]) == len(opened.group(2)):
                if body.strip().count(opened.group(2)[0]) == len(opened.group(2)):
                    in_fence = True
                    fence = opened.group(2)
                    continue
        elif re.match(rf"^(?: {{0,3}}){re.escape(fence)}+\s*$", body):
            in_fence = False
            fence = ""
            continue
        if in_fence:
            continue
        match = _RECORD_HEADING.match(body)
        plain = re.match(r"^(#{1,6})[ \t]+\S", body)
        if match:
            headings.append((start, len(match.group(1)), match.group(2), "record"))
        elif plain:
            headings.append((start, len(plain.group(1)), "", "heading"))
    spans = []
    for index, (start, level, record_id, kind) in enumerate(headings):
        if kind != "record":
            continue
        end = len(text)
        for later_start, later_level, _later_id, _later_kind in headings[index + 1 :]:
            if later_level <= level:
                end = later_start
                break
        spans.append((start, end, record_id))
    return spans


def _assert_unsplit(source: str, start: int, end: int, chunks: list[dict]) -> None:
    assert start < end
    covering = []
    for chunk in chunks:
        meta = chunk["metadata"]
        chunk_start = meta["char_start"]
        chunk_end = meta["char_end"]
        assert not (start < chunk_start < end)
        assert not (start < chunk_end < end)
        if chunk_start <= start and chunk_end >= end:
            covering.append(chunk)
    assert len(covering) == 1
    assert source[start:end] in covering[0]["text"]


def test_private_data_directory_is_gitignored():
    result = subprocess.run(
        ["git", "check-ignore", "-q", "data/private/istqb/x.pdf"],
        cwd=REPO_ROOT,
        check=False,
    )
    assert result.returncode == 0


def test_rag_requirements_use_exact_pins():
    text = (REPO_ROOT / "app" / "requirements-rag.txt").read_text(encoding="utf-8")
    pins = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, version = stripped.split("==")
        pins.append((name, version))
    assert pins == [
        ("langchain-core", "1.9.5"),
        ("langchain-text-splitters", "1.2.0"),
        ("langchain-google-genai", "4.5.4"),
        ("langchain-ollama", "1.2.0"),
        ("langgraph", "1.3.4"),
        ("sqlite-vec", "0.1.9"),
        ("pypdf", "7.4.1"),
        ("mcp", "2.3.0"),
    ]
    names = {name for name, _version in pins}
    assert "langchain" not in names
    assert "langchain-community" not in names
    assert "torch" not in names
    assert "sentence-transformers" not in names
    assert "langfuse" not in names


def test_corpora_are_fictional_and_separate_tenants():
    petpal_files = sorted(PETPAL.glob("*.md"))
    booknook_files = sorted(BOOKNOOK.glob("*.md"))
    assert [path.name for path in petpal_files] == ["bugs.md", "requirements.md", "test-plan.md"]
    assert [path.name for path in booknook_files] == ["requirements.md"]
    petpal = "\n".join(path.read_text(encoding="utf-8") for path in petpal_files)
    booknook = "\n".join(path.read_text(encoding="utf-8") for path in booknook_files)
    assert "REQ-BOOK-03" in petpal
    assert "TC-014" in petpal
    assert "BUG-107" in petpal
    assert "```" in petpal
    assert "| --- |" in petpal
    assert "REQ-NOOK-04" in booknook
    assert "PetPal" not in booknook
    assert "BookNook" not in petpal
    for blob in (petpal, booknook):
        assert "ISTQB" not in blob
        assert "CTFL" not in blob


def test_sample_chunks_keep_records_offsets_and_tenants():
    first = _samples()
    second = _samples()
    assert first == second
    assert first["chunk_size"] == 1400
    assert first["chunk_overlap"] == 210
    chunks = first["chunks"]
    assert chunks

    by_doc: dict[str, list[dict]] = {}
    for chunk in chunks:
        meta = chunk["metadata"]
        assert tuple(meta) == _METADATA_FIELDS
        assert meta["licence_class"] == "synthetic"
        assert meta["copyright_holder"] == ""
        assert meta["page"] == ""
        by_doc.setdefault(meta["doc_id"], []).append(chunk)

    sources = {
        "petpal-requirements-v2": (PETPAL / "requirements.md").read_text(encoding="utf-8"),
        "petpal-test-plan-v2": (PETPAL / "test-plan.md").read_text(encoding="utf-8"),
        "petpal-bugs-v1": (PETPAL / "bugs.md").read_text(encoding="utf-8"),
        "booknook-requirements-v1": (BOOKNOOK / "requirements.md").read_text(encoding="utf-8"),
    }
    file_hashes = {
        "petpal-requirements-v2": hashlib.sha256((PETPAL / "requirements.md").read_bytes()).hexdigest(),
        "petpal-test-plan-v2": hashlib.sha256((PETPAL / "test-plan.md").read_bytes()).hexdigest(),
        "petpal-bugs-v1": hashlib.sha256((PETPAL / "bugs.md").read_bytes()).hexdigest(),
        "booknook-requirements-v1": hashlib.sha256((BOOKNOOK / "requirements.md").read_bytes()).hexdigest(),
    }
    assert set(by_doc) == set(sources)

    expected_records = {
        "petpal-requirements-v2": {"REQ-BOOK-03", "REQ-BOOK-04", "REQ-BOOK-11"},
        "petpal-test-plan-v2": {"TC-014", "TC-015", "TC-018"},
        "petpal-bugs-v1": {"BUG-107", "BUG-108", "BUG-112"},
        "booknook-requirements-v1": {"REQ-NOOK-01", "REQ-NOOK-04"},
    }
    for doc_id, source in sources.items():
        doc_chunks = by_doc[doc_id]
        _assert_offsets(source, doc_chunks)
        for chunk in doc_chunks:
            meta = chunk["metadata"]
            assert meta["source_file_hash"] == file_hashes[doc_id]
            tenant = "booknook" if doc_id.startswith("booknook") else "default"
            assert meta["tenant_id"] == tenant
        for start, end in _table_spans(source) + _fence_spans(source):
            _assert_unsplit(source, start, end, doc_chunks)
        found = {}
        for chunk in doc_chunks:
            record_id = chunk["metadata"]["record_id"]
            if record_id:
                found.setdefault(record_id, []).append(chunk)
        assert set(found) == expected_records[doc_id]
        for record_id, record_chunks in found.items():
            assert len(record_chunks) == 1
            assert record_id in record_chunks[0]["text"]
            assert record_id in record_chunks[0]["metadata"]["heading_path"]

    booking = next(
        chunk
        for chunk in by_doc["petpal-requirements-v2"]
        if chunk["metadata"]["record_id"] == "REQ-BOOK-03"
    )
    assert "Booking" in booking["metadata"]["heading_path"]
    assert "24 hours before the appointment start" in booking["text"]
    assert booking["metadata"]["section_id"] == ""
    assert booking["metadata"]["section_title"] == ""
    assert "| Grooming | 24 hours |" in booking["text"]

    plan = next(
        chunk for chunk in by_doc["petpal-test-plan-v2"] if chunk["metadata"]["record_id"] == "TC-014"
    )
    assert "Cancel 23 hours before the start" in plan["text"]

    bug = next(chunk for chunk in by_doc["petpal-bugs-v1"] if chunk["metadata"]["record_id"] == "BUG-107")
    assert "Severity 2" in bug["text"]
    assert "Fixed in release 1.2" in bug["text"]

    lamp = next(
        chunk
        for chunk in by_doc["booknook-requirements-v1"]
        if chunk["metadata"]["record_id"] == "REQ-NOOK-04"
    )
    assert lamp["metadata"]["section_id"] == "1.2"
    assert lamp["metadata"]["section_title"] == "Quiet hour"
    assert lamp["metadata"]["tenant_id"] == "booknook"
    assert "dim amber" in lamp["text"]


def test_short_headings_stay_apart():
    text = "# Demo\n\n## Alpha\n\nThe alpha studio opens at nine.\n\n## Beta\n\nThe beta studio opens at ten.\n"
    result = _chunk_text(text)
    chunks = result["chunks"]
    _assert_offsets(text, chunks)
    alpha = [chunk for chunk in chunks if "Alpha" in chunk["metadata"]["heading_path"]]
    beta = [chunk for chunk in chunks if "Beta" in chunk["metadata"]["heading_path"]]
    assert alpha and beta
    assert all("Beta" not in chunk["text"] for chunk in alpha)
    assert all("Alpha" not in chunk["text"] for chunk in beta)


def test_long_prose_overlaps_inside_the_character_budget():
    words = " ".join(f"w{index:04d}" for index in range(500))
    text = f"# Notes\n\n## Padding\n\n{words}\n"
    result = _chunk_text(text)
    chunks = result["chunks"]
    assert result["chunk_size"] == 1400
    assert result["chunk_overlap"] == 210
    _assert_offsets(text, chunks)
    assert all(len(chunk["text"]) <= 1400 for chunk in chunks)
    prose = [chunk for chunk in chunks if "w0000" in chunk["text"] or "w0499" in chunk["text"] or "w0200" in chunk["text"]]
    assert len(prose) >= 2
    covered = set()
    for chunk in chunks:
        for token in re.findall(r"w\d{4}", chunk["text"]):
            covered.add(token)
    assert covered == {f"w{index:04d}" for index in range(500)}
    ordered = sorted(chunks, key=lambda chunk: chunk["metadata"]["char_start"])
    overlaps = []
    for earlier, later in zip(ordered, ordered[1:]):
        earlier_end = earlier["metadata"]["char_end"]
        later_start = later["metadata"]["char_start"]
        if later_start < earlier_end:
            overlaps.append(earlier_end - later_start)
    assert overlaps
    assert max(overlaps) <= 400


def _assert_non_whitespace_covered(source: str, chunks: list[dict]) -> None:
    covered = [False] * len(source)
    for chunk in chunks:
        start = chunk["metadata"]["char_start"]
        end = chunk["metadata"]["char_end"]
        for offset in range(start, end):
            covered[offset] = True
    for offset, flag in enumerate(covered):
        if not flag and not source[offset].isspace():
            raise AssertionError(f"non-whitespace at offset {offset} was not covered")


def _long_synthetic_paragraphs(count: int = 25) -> list[str]:
    return [
        f"Paragraph {index:02d}. "
        + ("Synthetic local prose for exact-slice mapping checks. " * 6)
        for index in range(count)
    ]


def test_prose_with_repeated_blank_lines_maps_exact_slices():
    paragraphs = _long_synthetic_paragraphs()
    for joiner, label in (
        ("\n\n\n", "triple"),
        ("\n\n\n\n", "quad"),
        ("\n \n", "nl-space-nl"),
    ):
        text = f"# Doc\n\n## Section\n\n{joiner.join(paragraphs)}\n"
        result = _chunk_text(text, doc_id=f"blank-{label}")
        chunks = result["chunks"]
        assert chunks, label
        _assert_offsets(text, chunks)
        _assert_non_whitespace_covered(text, chunks)
        assert all(len(chunk["text"]) <= 1400 for chunk in chunks)
        assert any(
            f"Paragraph {index:02d}." in chunk["text"]
            for chunk in chunks
            for index in (0, 12, 24)
        )


def test_prose_with_multiple_spaces_maps_exact_slices():
    tokens = [f"token{index:03d}" + ("y" * 30) for index in range(100)]
    text = f"# Doc\n\n## Section\n\n{'  '.join(tokens)}\n"
    result = _chunk_text(text, doc_id="multi-space")
    chunks = result["chunks"]
    assert chunks
    _assert_offsets(text, chunks)
    _assert_non_whitespace_covered(text, chunks)
    assert all(len(chunk["text"]) <= 1400 for chunk in chunks)
    covered = set()
    for chunk in chunks:
        covered.update(re.findall(r"token\d{3}", chunk["text"]))
    assert covered == {f"token{index:03d}" for index in range(100)}


def test_long_multi_paragraph_prose_preserves_size_and_coverage():
    paragraphs = _long_synthetic_paragraphs(40)
    body = "\n\n".join(paragraphs)
    text = f"# Notes\n\n## Body\n\n{body}\n"
    result = _chunk_text(text, doc_id="multi-para")
    chunks = result["chunks"]
    assert result["chunk_size"] == 1400
    assert result["chunk_overlap"] == 210
    assert len(chunks) >= 2
    _assert_offsets(text, chunks)
    _assert_non_whitespace_covered(text, chunks)
    assert all(len(chunk["text"]) <= 1400 for chunk in chunks)
    covered = set()
    for chunk in chunks:
        covered.update(re.findall(r"Paragraph \d{2}\.", chunk["text"]))
    assert covered == {f"Paragraph {index:02d}." for index in range(40)}


def test_long_table_fence_and_records_stay_whole():
    rows = "\n".join(
        [
            "| Add-on | Note |",
            "| --- | --- |",
            *(
                f"| add-on-{index:02d} | invented grooming extra number {index:02d} for a small pet |"
                for index in range(40)
            ),
        ]
    )
    fence_body = "\n".join(f"line {index:02d} keeps this fence together" for index in range(40))
    record_body = "\n".join(f"Record sentence {index:02d} stays with the record id." for index in range(40))
    feeding = "\n".join(f"Feeding note {index:02d} belongs to the same log entry." for index in range(40))
    text = f"""# Fixture

## Catalogue

{rows}

## Snippet

```text
{fence_body}
```

## Records

### REQ-LONG-01 Oversized record

MARKER-START
{record_body}

| inside | record |
| --- | --- |
| row | stays |

```text
fence inside the record stays inside the record
```
MARKER-END

### FL-9.1.4 Afternoon feeding log

FEED-START
{feeding}
FEED-END
"""
    result = _chunk_text(text)
    chunks = result["chunks"]
    _assert_offsets(text, chunks)
    for start, end in _table_spans(text) + _fence_spans(text):
        _assert_unsplit(text, start, end, chunks)
    for start, end, record_id in _record_spans(text):
        matches = [chunk for chunk in chunks if chunk["metadata"]["record_id"] == record_id]
        assert len(matches) == 1
        chunk = matches[0]
        assert chunk["metadata"]["char_start"] <= start
        assert chunk["metadata"]["char_end"] >= end
        assert len(chunk["text"]) > 1400
    oversized = next(chunk for chunk in chunks if chunk["metadata"]["record_id"] == "REQ-LONG-01")
    assert "MARKER-START" in oversized["text"] and "MARKER-END" in oversized["text"]
    assert "fence inside the record stays inside the record" in oversized["text"]
    feeding_chunk = next(chunk for chunk in chunks if chunk["metadata"]["record_id"] == "FL-9.1.4")
    assert "FEED-START" in feeding_chunk["text"] and "FEED-END" in feeding_chunk["text"]
    catalogue = text[text.index("| add-on-00"): text.index("## Snippet")]
    assert len(catalogue) > 1400
    assert any(len(chunk["text"]) > 1400 and "add-on-00" in chunk["text"] and "add-on-39" in chunk["text"] for chunk in chunks)
