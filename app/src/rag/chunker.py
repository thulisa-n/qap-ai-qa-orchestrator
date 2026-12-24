"""Split Markdown into citation chunks with exact source offsets.

Prose goes through ``MarkdownHeaderTextSplitter`` and then
``RecursiveCharacterTextSplitter`` (1,400 characters, 210 of overlap, which
is 15 percent). A hand-built pass keeps each ``REQ-``, ``TC-``, ``BUG-``, and
``FL-`` record as one chunk, and it keeps every table and fenced code block
whole.

``page_content`` is always ``source[char_start:char_end]`` on the decoded
UTF-8 text. ``content_hash`` is the SHA-256 of that slice.
``source_file_hash`` is the SHA-256 of the file bytes when the text came
from a sample file.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from langchain_core.documents import Document
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)

from app.src.rag.loader import LoaderError, load_sample_documents

CHUNK_SIZE = 1400
CHUNK_OVERLAP = 210
MAX_SOURCE_CHARS = 1_000_000
MAX_CHUNK_COUNT = 10_000
MAX_CLI_STDIN_BYTES = 2_000_000

_HEADERS = (
    ("#", "h1"),
    ("##", "h2"),
    ("###", "h3"),
    ("####", "h4"),
    ("#####", "h5"),
    ("######", "h6"),
)
_HEADER_KEYS = ("h1", "h2", "h3", "h4", "h5", "h6")

_HEADER_SPLITTER = MarkdownHeaderTextSplitter(
    headers_to_split_on=list(_HEADERS),
    strip_headers=False,
    return_each_line=True,
)
_RECURSIVE_SPLITTER = RecursiveCharacterTextSplitter(
    chunk_size=CHUNK_SIZE,
    chunk_overlap=CHUNK_OVERLAP,
    length_function=len,
    separators=["\n\n", "\n", " ", ""],
    keep_separator=False,
    strip_whitespace=False,
)

_RECORD_HEADING = re.compile(
    r"^(?P<id>(?:REQ|TC|BUG|FL)-[A-Z0-9]+(?:[.-][A-Z0-9]+)*)\b"
)
_NUMBERED_HEADING = re.compile(r"^(?P<id>\d+(?:\.\d+)*)(?:\s+(?P<title>\S.*))?$")
_FENCE_OPEN = re.compile(r"^(?P<indent> {0,3})(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_TABLE_DELIMITER = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")

_REQUIRED_METADATA = (
    "tenant_id",
    "doc_id",
    "source_name",
    "source_version",
    "source_date",
    "source_file_hash",
)


class ChunkMapError(ValueError):
    """Raised when a splitter piece cannot be mapped onto the source text."""


@dataclass(frozen=True)
class _Block:
    start: int
    end: int
    metadata: dict[str, str]


def chunk_samples(root: Path | None = None) -> list[Document]:
    """Chunk every committed synthetic sample."""
    chunks: list[Document] = []
    for document in load_sample_documents(root):
        chunks.extend(chunk_document(document))
    return chunks


def chunk_text(source: str, metadata: Mapping[str, object]) -> list[Document]:
    """Chunk one Markdown string.

    Missing ``licence_class`` defaults to ``synthetic``. Missing
    ``source_file_hash`` is the SHA-256 of the UTF-8 text.
    """
    _guard_source_size(source)
    meta = dict(metadata)
    meta.setdefault("licence_class", "synthetic")
    meta.setdefault("copyright_holder", "")
    meta.setdefault(
        "source_file_hash",
        hashlib.sha256(source.encode("utf-8")).hexdigest(),
    )
    return chunk_document(Document(page_content=source, metadata=meta))


def chunk_document(document: Document) -> list[Document]:
    """Chunk one loaded document, copying its identity metadata onto each piece."""
    metadata = document.metadata
    missing = [key for key in _REQUIRED_METADATA if not metadata.get(key)]
    if missing:
        joined = ", ".join(missing)
        raise ValueError(f"document is missing metadata: {joined}")
    _guard_source_size(document.page_content)
    return _chunk_source(
        document.page_content,
        tenant_id=str(metadata["tenant_id"]),
        doc_id=str(metadata["doc_id"]),
        source_name=str(metadata["source_name"]),
        source_version=str(metadata["source_version"]),
        source_date=str(metadata["source_date"]),
        licence_class=str(metadata.get("licence_class") or "synthetic"),
        copyright_holder=str(metadata.get("copyright_holder") or ""),
        source_file_hash=str(metadata["source_file_hash"]),
    )


def _guard_source_size(source: str) -> None:
    if len(source) > MAX_SOURCE_CHARS:
        raise ValueError(
            f"source text exceeds limit of {MAX_SOURCE_CHARS} characters "
            f"({len(source)} characters)"
        )


def _guard_chunk_count(chunks: list[Document]) -> list[Document]:
    if len(chunks) > MAX_CHUNK_COUNT:
        raise ValueError(
            f"chunk count exceeds limit of {MAX_CHUNK_COUNT} "
            f"({len(chunks)} chunks)"
        )
    return chunks


def _chunk_source(
    source: str,
    *,
    tenant_id: str,
    doc_id: str,
    source_name: str,
    source_version: str,
    source_date: str,
    licence_class: str,
    copyright_holder: str,
    source_file_hash: str,
) -> list[Document]:
    blocks = _header_blocks(source)
    if not blocks:
        return []

    record_ranges = _record_ranges(blocks)
    record_indexes = {index for start, end, _record_id in record_ranges for index in range(start, end + 1)}
    chunks: list[Document] = []

    def emit(start: int, end: int, header_meta: Mapping[str, str], record_id: str) -> None:
        if start >= end:
            return
        text = source[start:end]
        if not text.strip():
            return
        if text != source[start:end]:
            raise ChunkMapError("chunk slice does not match the source")
        chunks.append(
            _make_chunk(
                text,
                start=start,
                end=end,
                header_meta=header_meta,
                record_id=record_id,
                tenant_id=tenant_id,
                doc_id=doc_id,
                source_name=source_name,
                source_version=source_version,
                source_date=source_date,
                licence_class=licence_class,
                copyright_holder=copyright_holder,
                source_file_hash=source_file_hash,
            )
        )

    for first, last, record_id in record_ranges:
        start = blocks[first].start
        end = _boundary_after(blocks, last, len(source))
        emit(start, end, blocks[first].metadata, record_id)

    index = 0
    while index < len(blocks):
        if index in record_indexes:
            index += 1
            continue
        meta = blocks[index].metadata
        last = index
        while (
            last + 1 < len(blocks)
            and (last + 1) not in record_indexes
            and blocks[last + 1].metadata == meta
        ):
            last += 1
        section_start = blocks[index].start
        section_end = _boundary_after(blocks, last, len(source))
        for piece_start, piece_end, record_id in _split_section(source[section_start:section_end]):
            emit(section_start + piece_start, section_start + piece_end, meta, record_id)
        index = last + 1

    if source[: blocks[0].start].strip():
        raise ChunkMapError("source text before the first header block was not chunked")
    return _guard_chunk_count(chunks)


def _split_section(section: str) -> list[tuple[int, int, str]]:
    """Return ``(start, end, record_id)`` slices of one non-record section."""
    fences = _find_fences(section)
    tables = _find_tables(section, fences)
    protected = sorted(fences + tables)
    for earlier, later in zip(protected, protected[1:]):
        if earlier[1] > later[0]:
            raise ChunkMapError("table and code fence overlap")

    pieces: list[tuple[int, int, str]] = []
    cursor = 0
    for start, end in protected:
        if cursor < start:
            pieces.extend((a, b, "") for a, b in _split_prose(section[cursor:start], cursor))
        pieces.append((start, end, ""))
        cursor = end
    if cursor < len(section):
        pieces.extend((a, b, "") for a, b in _split_prose(section[cursor:], cursor))
    return pieces


def _split_prose(text: str, base: int) -> list[tuple[int, int]]:
    if not text.strip():
        return []
    parts = _RECURSIVE_SPLITTER.split_text(text)
    spans: list[tuple[int, int]] = []
    search_from = 0
    previous_end = 0
    for part in parts:
        if not part.strip():
            continue
        located = _locate_prose_part(text, part, search_from, previous_end)
        if located is None:
            raise ChunkMapError("recursive splitter piece is not an exact source slice")
        start, end = located
        spans.append((base + start, base + end))
        search_from = start + 1
        previous_end = end

    covered = [False] * len(text)
    for start, end in spans:
        for offset in range(start - base, end - base):
            covered[offset] = True
    for offset, flag in enumerate(covered):
        if not flag and not text[offset].isspace():
            raise ChunkMapError("prose was dropped while splitting")
    return spans


def _locate_prose_part(
    text: str,
    part: str,
    search_from: int,
    previous_end: int,
) -> tuple[int, int] | None:
    """Map a recursive-splitter piece onto an exact ``[start, end)`` of ``text``.

    ``RecursiveCharacterTextSplitter`` with ``keep_separator=False`` drops empty
    splits and rejoins with a single separator, so pieces may collapse repeated
    blank lines or multiple spaces. Prefer an exact ``str.find``; otherwise align
    allowing longer whitespace runs in ``text`` than in ``part``.
    """
    window = max(0, previous_end - CHUNK_OVERLAP - len(part))
    for start_at in (window, search_from):
        found = text.find(part, start_at)
        if found >= 0 and text[found : found + len(part)] == part:
            return found, found + len(part)
    return _align_collapsed_separators(text, part, search_from)


def _align_collapsed_separators(
    text: str,
    part: str,
    search_from: int,
) -> tuple[int, int] | None:
    """Locate ``part`` in ``text`` when the splitter collapsed repeated whitespace."""
    if not part or search_from > len(text):
        return None
    token_start = 0
    while token_start < len(part) and part[token_start].isspace():
        token_start += 1
    token_end = token_start
    while token_end < len(part) and not part[token_end].isspace():
        token_end += 1
    token = part[token_start:token_end]
    if not token:
        return None
    position = search_from
    while position <= len(text) - len(token):
        found = text.find(token, position)
        if found < 0:
            return None
        candidate = found - token_start
        if candidate >= search_from:
            end = _match_with_flexible_whitespace(text, candidate, part)
            if end is not None:
                return candidate, end
        position = found + 1
    return None


def _match_with_flexible_whitespace(text: str, start: int, part: str) -> int | None:
    """Return end index if ``part`` matches ``text[start:]`` with expandable whitespace runs."""
    index = start
    cursor = 0
    while cursor < len(part):
        if part[cursor].isspace():
            if index >= len(text) or not text[index].isspace():
                return None
            while cursor < len(part) and part[cursor].isspace():
                cursor += 1
            while index < len(text) and text[index].isspace():
                index += 1
            continue
        if index >= len(text) or text[index] != part[cursor]:
            return None
        index += 1
        cursor += 1
    return index


def _header_blocks(source: str) -> list[_Block]:
    """Map ``MarkdownHeaderTextSplitter`` blocks back onto source offsets."""
    documents = _HEADER_SPLITTER.split_text(source)
    lines, starts = _newline_lines(source)
    index = 0
    blocks: list[_Block] = []
    for document in documents:
        parts = document.page_content.split("\n")
        while index < len(lines) and lines[index].strip() == "":
            index += 1
        if index >= len(lines):
            raise ChunkMapError("header splitter produced a block past the end of the source")
        start_index = index
        for part in parts:
            if index >= len(lines) or lines[index].strip() != part:
                raise ChunkMapError(
                    "header splitter block is not a line-stripped slice of the source"
                )
            index += 1
        end_index = index - 1
        metadata = {key: str(value) for key, value in document.metadata.items()}
        blocks.append(
            _Block(
                starts[start_index],
                starts[end_index] + len(lines[end_index]),
                metadata,
            )
        )
    while index < len(lines) and lines[index].strip() == "":
        index += 1
    if index < len(lines):
        raise ChunkMapError("source text was left outside header blocks")
    return blocks


def _newline_lines(source: str) -> tuple[list[str], list[int]]:
    lines = source.split("\n")
    starts: list[int] = []
    offset = 0
    for index, line in enumerate(lines):
        starts.append(offset)
        offset += len(line)
        if index != len(lines) - 1:
            offset += 1
    return lines, starts


def _record_ranges(blocks: list[_Block]) -> list[tuple[int, int, str]]:
    ranges: list[tuple[int, int, str]] = []
    index = 0
    while index < len(blocks):
        record_id = _deepest_record_id(blocks[index].metadata)
        if record_id is None:
            index += 1
            continue
        last = index
        while last + 1 < len(blocks) and _deepest_record_id(blocks[last + 1].metadata) == record_id:
            last += 1
        ranges.append((index, last, record_id))
        index = last + 1
    return ranges


def _deepest_record_id(metadata: Mapping[str, str]) -> str | None:
    found: list[str] = []
    for key in _HEADER_KEYS:
        value = metadata.get(key, "")
        match = _RECORD_HEADING.match(value.strip())
        if match:
            found.append(match.group("id"))
    if not found:
        return None
    return found[-1]


def _boundary_after(blocks: list[_Block], last: int, source_length: int) -> int:
    if last + 1 < len(blocks):
        return blocks[last + 1].start
    return source_length


def _section_fields(metadata: Mapping[str, str]) -> tuple[str, str]:
    for key in reversed(_HEADER_KEYS):
        value = metadata.get(key, "").strip()
        match = _NUMBERED_HEADING.match(value)
        if match:
            return match.group("id"), match.group("title") or ""
    return "", ""


def _heading_path(metadata: Mapping[str, str]) -> str:
    parts = [metadata[key].strip() for key in _HEADER_KEYS if metadata.get(key, "").strip()]
    return " > ".join(parts)


def _make_chunk(
    text: str,
    *,
    start: int,
    end: int,
    header_meta: Mapping[str, str],
    record_id: str,
    tenant_id: str,
    doc_id: str,
    source_name: str,
    source_version: str,
    source_date: str,
    licence_class: str,
    copyright_holder: str,
    source_file_hash: str,
) -> Document:
    section_id, section_title = _section_fields(header_meta)
    return Document(
        page_content=text,
        metadata={
            "tenant_id": tenant_id,
            "doc_id": doc_id,
            "source_name": source_name,
            "source_version": source_version,
            "source_date": source_date,
            "section_id": section_id,
            "section_title": section_title,
            "heading_path": _heading_path(header_meta),
            "page": "",
            "record_id": record_id,
            "licence_class": licence_class,
            "copyright_holder": copyright_holder,
            "source_file_hash": source_file_hash,
            "char_start": start,
            "char_end": end,
            "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        },
    )


def _line_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        newline = len(line) - len(line.rstrip("\n"))
        body = line[:-newline] if newline else line
        spans.append((offset, offset + len(line), body))
        offset += len(line)
    return spans


def _find_fences(text: str) -> list[tuple[int, int]]:
    lines = _line_spans(text)
    spans: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        start, _end, body = lines[index]
        opened = _FENCE_OPEN.match(body)
        if opened is None:
            index += 1
            continue
        fence = opened.group("fence")
        closing = index + 1
        while closing < len(lines):
            if _is_closing_fence(lines[closing][2], fence):
                spans.append((start, lines[closing][1]))
                index = closing + 1
                break
            closing += 1
        else:
            spans.append((start, len(text)))
            break
    return spans


def _is_closing_fence(body: str, fence: str) -> bool:
    match = re.match(r"^(?: {0,3})(?P<fence>`{3,}|~{3,})\s*$", body)
    if match is None:
        return False
    marker = match.group("fence")
    return marker[0] == fence[0] and len(marker) >= len(fence)


def _find_tables(text: str, fences: list[tuple[int, int]]) -> list[tuple[int, int]]:
    def inside_fence(position: int) -> bool:
        return any(start <= position < end for start, end in fences)

    lines = _line_spans(text)
    spans: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        start, end, body = lines[index]
        if inside_fence(start) or _TABLE_DELIMITER.match(body) is None:
            index += 1
            continue
        table_start = start
        if index > 0:
            prev_start, _prev_end, prev_body = lines[index - 1]
            if (
                not inside_fence(prev_start)
                and _is_table_row(prev_body)
                and _TABLE_DELIMITER.match(prev_body) is None
            ):
                table_start = prev_start
        table_end = end
        closing = index + 1
        while closing < len(lines):
            row_start, row_end, row_body = lines[closing]
            if inside_fence(row_start) or not _is_table_row(row_body):
                break
            table_end = row_end
            closing += 1
        spans.append((table_start, table_end))
        index = closing
    return spans


def _is_table_row(body: str) -> bool:
    stripped = body.strip()
    return "|" in stripped


def _serialise(document: Document) -> dict[str, object]:
    return {"text": document.page_content, "metadata": document.metadata}


def main() -> int:
    """Read a JSON request on stdin and write chunks as JSON."""
    raw = sys.stdin.buffer.read(MAX_CLI_STDIN_BYTES + 1)
    if len(raw) > MAX_CLI_STDIN_BYTES:
        print(
            f"chunker stdin exceeds limit of {MAX_CLI_STDIN_BYTES} bytes",
            file=sys.stderr,
        )
        return 1
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        print(f"chunker expected JSON on stdin: {exc}", file=sys.stderr)
        return 1
    mode = payload.get("mode")
    try:
        if mode == "samples":
            root = Path(payload["repo_root"]) if payload.get("repo_root") else None
            documents = chunk_samples(root)
        elif mode == "text":
            text = payload.get("text", "")
            if not isinstance(text, str):
                print("chunker text mode requires a string 'text' field", file=sys.stderr)
                return 1
            documents = chunk_text(text, payload.get("metadata") or {})
        else:
            print("chunker mode must be 'samples' or 'text'", file=sys.stderr)
            return 1
    except (OSError, UnicodeError, ValueError, ChunkMapError, LoaderError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    json.dump(
        {
            "chunk_size": CHUNK_SIZE,
            "chunk_overlap": CHUNK_OVERLAP,
            "max_source_chars": MAX_SOURCE_CHARS,
            "max_chunk_count": MAX_CHUNK_COUNT,
            "chunks": [_serialise(document) for document in documents],
        },
        sys.stdout,
    )
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
