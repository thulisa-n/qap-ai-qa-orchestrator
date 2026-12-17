"""Extract local PDF text into LangChain documents and chunk them.

Each page becomes a document whose ``page`` metadata is the 1-based page
number. Numbered headings such as ``4.2 Studio window checks`` and record
lines (``FL-…``, ``REQ-…``, ``TC-…``, ``BUG-…``) are promoted to Markdown
headings, then the PR 1 chunker keeps each record whole and attaches the
section metadata. ``page`` on a chunk is the page where that chunk starts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from langchain_core.documents import Document
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from app.src.rag.chunker import ChunkMapError, chunk_document

_SECTION_LINE = re.compile(
    r"^(?P<id>\d{1,2}(?:\.\d{1,2}){0,5})(?P<dot>\.)?[ \t]+(?P<title>[A-Za-z].*)$"
)
_RECORD_LINE = re.compile(
    r"^(?P<id>(?:REQ|TC|BUG|FL)-[A-Z0-9]+(?:[.-][A-Z0-9]+)*)\b"
)
_FENCE_OPEN = re.compile(r"^(?P<indent> {0,3})(?P<fence>`{3,}|~{3,})(?P<info>.*)$")

_MAX_SECTION_CHARS = 160
_MAX_RECORD_CHARS = 500
_MAX_SINGLE_TITLE = 80

MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PDF_PAGES = 500
MAX_PDF_CHARS = 2_000_000


class PdfExtractError(ValueError):
    """Raised when a local PDF cannot be turned into chunks."""


@dataclass(frozen=True)
class PdfExtraction:
    """Page documents plus the Markdown text the chunker indexes."""

    pages: tuple[Document, ...]
    markdown: str
    page_spans: tuple[tuple[int, int, int], ...]


def extract_pdf(path: Path) -> PdfExtraction:
    """Read one PDF and return one document per page, plus joined Markdown."""
    if path.is_symlink():
        raise PdfExtractError(f"refusing to follow symlink: {path}")
    if not path.is_file():
        raise PdfExtractError(f"PDF not found: {path}")
    size = path.stat().st_size
    if size > MAX_PDF_BYTES:
        raise PdfExtractError(
            f"PDF exceeds size limit of {MAX_PDF_BYTES} bytes ({size} bytes)"
        )
    try:
        reader = PdfReader(path)
        page_count = len(reader.pages)
        if page_count > MAX_PDF_PAGES:
            raise PdfExtractError(
                f"PDF exceeds page limit of {MAX_PDF_PAGES} ({page_count} pages)"
            )
        raw_pages: list[str] = []
        pages: list[Document] = []
        total_chars = 0
        for number, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            total_chars += len(text)
            if total_chars > MAX_PDF_CHARS:
                raise PdfExtractError(
                    f"PDF exceeds character limit of {MAX_PDF_CHARS} "
                    f"({total_chars} characters after page {number})"
                )
            raw_pages.append(text)
            pages.append(Document(page_content=text, metadata={"page": number}))
    except PyPdfError as exc:
        raise PdfExtractError(f"Could not read the PDF: {exc}") from exc
    if not pages:
        raise PdfExtractError("The PDF has no pages.")
    markdown, spans = _promote_pages(raw_pages)
    if len(markdown) > MAX_PDF_CHARS:
        raise PdfExtractError(
            f"PDF Markdown exceeds character limit of {MAX_PDF_CHARS} "
            f"({len(markdown)} characters)"
        )
    return PdfExtraction(pages=tuple(pages), markdown=markdown, page_spans=spans)


def chunk_pdf(path: Path, metadata: Mapping[str, object]) -> tuple[list[Document], PdfExtraction]:
    """Extract ``path`` and chunk it, copying ``metadata`` onto every chunk."""
    extraction = extract_pdf(path)
    if not extraction.markdown.strip():
        raise PdfExtractError("The PDF has no extractable text.")
    try:
        chunks = chunk_document(Document(page_content=extraction.markdown, metadata=dict(metadata)))
    except (ValueError, ChunkMapError) as exc:
        raise PdfExtractError(str(exc)) from exc
    for chunk in chunks:
        page = _page_at(int(chunk.metadata["char_start"]), extraction.page_spans)
        if page is not None:
            chunk.metadata["page"] = page
    if not chunks:
        raise PdfExtractError("The PDF produced no chunks.")
    return chunks, extraction


def _promote_pages(raw_pages: list[str]) -> tuple[str, tuple[tuple[int, int, int], ...]]:
    """Turn plain page text into one Markdown document with page spans."""
    section_level = 0
    fence = ""
    pieces: list[str] = []
    spans: list[tuple[int, int, int]] = []
    cursor = 0
    for number, raw in enumerate(raw_pages, start=1):
        normalised = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
        lines_out: list[str] = []
        for line in normalised.split("\n"):
            body = line.rstrip()
            if fence:
                lines_out.append(body)
                if _is_closing_fence(body, fence):
                    fence = ""
                continue
            opened = _FENCE_OPEN.match(body)
            if opened is not None:
                fence = opened.group("fence")
                lines_out.append(body)
                continue
            promoted, section_level = _promote_line(body, section_level)
            lines_out.append(promoted)
        page_text = "\n".join(lines_out)
        if not page_text.endswith("\n"):
            page_text += "\n"
        start = cursor
        pieces.append(page_text)
        cursor += len(page_text)
        spans.append((start, cursor, number))
    return "".join(pieces), tuple(spans)


def _promote_line(body: str, section_level: int) -> tuple[str, int]:
    stripped = body.strip()
    if not stripped:
        return "", section_level
    section = _section_heading(stripped)
    if section is not None:
        section_id, title = section
        section_level = min(section_id.count(".") + 1, 6)
        return f"{'#' * section_level} {section_id} {title}", section_level
    if _RECORD_LINE.match(stripped) and len(stripped) <= _MAX_RECORD_CHARS:
        level = min(6, max(section_level + 1, 1))
        return f"{'#' * level} {stripped}", section_level
    return body, section_level


def _section_heading(stripped: str) -> tuple[str, str] | None:
    if len(stripped) > _MAX_SECTION_CHARS:
        return None
    match = _SECTION_LINE.match(stripped)
    if match is None:
        return None
    section_id = match.group("id")
    title = match.group("title").strip()
    if not title:
        return None
    single_number = "." not in section_id
    if single_number and match.group("dot"):
        return None
    if single_number and (title.endswith(".") or len(title) > _MAX_SINGLE_TITLE):
        return None
    return section_id, title


def _is_closing_fence(body: str, fence: str) -> bool:
    match = re.match(r"^(?: {0,3})(?P<fence>`{3,}|~{3,})\s*$", body)
    if match is None:
        return False
    marker = match.group("fence")
    return marker[0] == fence[0] and len(marker) >= len(fence)


def _page_at(offset: int, spans: tuple[tuple[int, int, int], ...]) -> int | None:
    for start, end, page in spans:
        if start <= offset < end:
            return page
    return None
