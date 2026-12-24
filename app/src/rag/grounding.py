"""Hand-written grounding check and licensed-reference quote limits.

Gate 2: the model returns JSON with ``answerable``, ``answer``, and ``claims``
with chunk ids and verbatim quotes. Every id must have been retrieved, every
quote must appear in its chunk, and at least one citation is required.
Otherwise refuse ``ungrounded_answer``. ``answerable: false`` refuses
``model_declined``.

Quote limits for ``licensed_reference`` chunks: at most 300 characters per
quote and 600 characters quoted per answer, and never a whole section. Trim
when safe; refuse when trimming would break the answer.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from langchain_core.documents import Document

from app.src.rag.provider_policy import LICENSED_REFERENCE
from app.src.rag.result import Citation, RefusalReason

MAX_QUOTE_CHARS = 300
MAX_ANSWER_QUOTE_CHARS = 600

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class Claim:
    chunk_id: str
    quote: str


@dataclass
class ModelAnswer:
    answerable: bool
    answer: str
    claims: list[Claim] = field(default_factory=list)


@dataclass(frozen=True)
class GroundingOutcome:
    ok: bool
    refusal_reason: RefusalReason | None
    answer: str | None
    citations: tuple[Citation, ...]
    detail: str = ""


def parse_model_answer(raw: str) -> ModelAnswer:
    """Parse the model's JSON payload into a ``ModelAnswer``."""
    text = (raw or "").strip()
    text = _JSON_FENCE.sub("", text).strip()
    if not text:
        raise ValueError("Model returned an empty answer payload.")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        # Tolerate a leading/trailing prose wrapper around a JSON object.
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"Model answer is not JSON: {exc}") from exc
        try:
            payload = json.loads(text[start : end + 1])
        except json.JSONDecodeError as inner:
            raise ValueError(f"Model answer is not JSON: {inner}") from inner
    if not isinstance(payload, dict):
        raise ValueError("Model answer JSON must be an object.")
    answerable = bool(payload.get("answerable"))
    answer = payload.get("answer")
    if answer is None:
        answer = ""
    if not isinstance(answer, str):
        raise ValueError("Model answer field must be a string.")
    raw_claims = payload.get("claims") or payload.get("citations") or []
    if not isinstance(raw_claims, list):
        raise ValueError("Model claims must be a list.")
    claims: list[Claim] = []
    for item in raw_claims:
        if not isinstance(item, dict):
            raise ValueError("Each claim must be an object.")
        chunk_id = item.get("chunk_id") or item.get("chunkId") or item.get("id")
        quote = item.get("quote") or item.get("text") or ""
        if not isinstance(chunk_id, str) or not chunk_id.strip():
            raise ValueError("Each claim needs a chunk_id.")
        if not isinstance(quote, str):
            raise ValueError("Each claim quote must be a string.")
        claims.append(Claim(chunk_id=chunk_id.strip(), quote=quote))
    return ModelAnswer(answerable=answerable, answer=answer, claims=claims)


def check_grounding(
    model_answer: ModelAnswer,
    documents: Sequence[Document],
) -> GroundingOutcome:
    """Validate ids, verbatim quotes, and the answerable flag."""
    if not model_answer.answerable:
        return GroundingOutcome(
            ok=False,
            refusal_reason="model_declined",
            answer=None,
            citations=(),
            detail="Model set answerable to false.",
        )
    if not model_answer.claims:
        return GroundingOutcome(
            ok=False,
            refusal_reason="ungrounded_answer",
            answer=None,
            citations=(),
            detail="Answer has no citations.",
        )
    by_id = {_document_id(document): document for document in documents}
    citations: list[Citation] = []
    for index, claim in enumerate(model_answer.claims, start=1):
        document = by_id.get(claim.chunk_id)
        if document is None:
            return GroundingOutcome(
                ok=False,
                refusal_reason="ungrounded_answer",
                answer=None,
                citations=(),
                detail=f"Unknown chunk id {claim.chunk_id!r}.",
            )
        if not claim.quote or not _quote_in_chunk(claim.quote, document.page_content):
            return GroundingOutcome(
                ok=False,
                refusal_reason="ungrounded_answer",
                answer=None,
                citations=(),
                detail=f"Quote for {claim.chunk_id!r} is not verbatim in its chunk.",
            )
        citations.append(_citation_from_document(document, claim.quote, index))
    answer_text = (model_answer.answer or "").strip()
    if not answer_text:
        return GroundingOutcome(
            ok=False,
            refusal_reason="ungrounded_answer",
            answer=None,
            citations=(),
            detail="Answerable response has an empty answer string.",
        )
    return GroundingOutcome(
        ok=True,
        refusal_reason=None,
        answer=answer_text,
        citations=tuple(citations),
    )


def apply_quote_limits(
    answer: str,
    citations: Sequence[Citation],
    documents: Sequence[Document],
) -> GroundingOutcome:
    """Enforce 300/600 limits on ``licensed_reference`` quotes.

    Non-reference citations are unchanged. Trimming shortens citation quotes
    only. If a quote is a whole section, or the answer embeds a quote that
    cannot be shortened without breaking it, refuse ``ungrounded_answer``.
    """
    by_id = {_document_id(document): document for document in documents}
    adjusted: list[Citation] = []
    licensed_budget = MAX_ANSWER_QUOTE_CHARS

    for citation in citations:
        document = by_id.get(citation.chunk_id)
        licence = citation.licence_class
        if document is not None:
            licence = str(document.metadata.get("licence_class") or licence)
        if licence != LICENSED_REFERENCE:
            adjusted.append(citation)
            continue

        quote = citation.quote
        chunk_text = document.page_content if document is not None else quote
        if _is_whole_section(quote, chunk_text):
            return GroundingOutcome(
                ok=False,
                refusal_reason="ungrounded_answer",
                answer=None,
                citations=(),
                detail="Quote covers a whole section; refusing rather than copying it.",
            )

        trimmed, ok = _trim_quote(quote, MAX_QUOTE_CHARS)
        if not ok:
            return GroundingOutcome(
                ok=False,
                refusal_reason="ungrounded_answer",
                answer=None,
                citations=(),
                detail="Quote exceeds the per-quote limit and cannot be trimmed safely.",
            )
        if trimmed != quote and _answer_depends_on_full_quote(answer, quote):
            return GroundingOutcome(
                ok=False,
                refusal_reason="ungrounded_answer",
                answer=None,
                citations=(),
                detail="Trimming the quote would break the answer text.",
            )
        if len(trimmed) > licensed_budget:
            further, ok = _trim_quote(trimmed, licensed_budget)
            if not ok or (
                further != quote and _answer_depends_on_full_quote(answer, quote)
            ):
                return GroundingOutcome(
                    ok=False,
                    refusal_reason="ungrounded_answer",
                    answer=None,
                    citations=(),
                    detail="Answer exceeds the per-answer quote budget.",
                )
            trimmed = further
        licensed_budget -= len(trimmed)
        if licensed_budget < 0:
            return GroundingOutcome(
                ok=False,
                refusal_reason="ungrounded_answer",
                answer=None,
                citations=(),
                detail="Answer exceeds the per-answer quote budget.",
            )
        adjusted.append(
            Citation(
                id=citation.id,
                doc_id=citation.doc_id,
                source_name=citation.source_name,
                source_version=citation.source_version,
                section_id=citation.section_id,
                section_title=citation.section_title,
                page=citation.page,
                record_id=citation.record_id,
                quote=trimmed,
                copyright=citation.copyright,
                licence_class=citation.licence_class,
                score=citation.score,
                chunk_id=citation.chunk_id,
            )
        )

    return GroundingOutcome(
        ok=True,
        refusal_reason=None,
        answer=answer,
        citations=tuple(adjusted),
    )


def _document_id(document: Document) -> str:
    return str(document.metadata.get("id") or document.id or "")


def _normalise_ws(text: str) -> str:
    """Collapse newlines, tabs, and repeated spaces to single spaces."""
    return " ".join(text.split())


def _quote_in_chunk(quote: str, chunk: str) -> bool:
    if not quote or not quote.strip():
        return False
    return _normalise_ws(quote) in _normalise_ws(chunk)


def _is_whole_section(quote: str, chunk: str) -> bool:
    """True when the quote is the entire chunk / section body."""
    left = _normalise_ws(quote)
    right = _normalise_ws(chunk)
    if not left or not right:
        return False
    return left == right


def _trim_quote(quote: str, limit: int) -> tuple[str, bool]:
    if limit <= 0:
        return "", False
    if len(quote) <= limit:
        return quote, True
    # Prefer a word boundary when there is room.
    cut = quote[:limit]
    if " " in cut and limit >= 20:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip()
    if not cut:
        return "", False
    return cut, True


def _answer_depends_on_full_quote(answer: str, quote: str) -> bool:
    """Refuse trimming when the answer body embeds the full original quote."""
    if not quote or not quote.strip() or len(quote) <= MAX_QUOTE_CHARS:
        # Still check: if answer contains the long quote, trimming citations alone
        # would leave the over-limit extract in the answer body.
        return False
    return _normalise_ws(quote) in _normalise_ws(answer)


def _citation_from_document(document: Document, quote: str, index: int) -> Citation:
    meta = document.metadata
    copyright_holder = str(meta.get("copyright_holder") or "")
    if copyright_holder and not copyright_holder.startswith("©"):
        copyright_line = f"© {copyright_holder}"
    else:
        copyright_line = copyright_holder
    page = meta.get("page", "")
    if page == "":
        page = None
    score_raw = meta.get("vector_score", meta.get("score", 0.0))
    try:
        score = float(score_raw)
    except (TypeError, ValueError):
        score = 0.0
    return Citation(
        id=f"C{index}",
        doc_id=str(meta.get("doc_id") or ""),
        source_name=str(meta.get("source_name") or ""),
        source_version=str(meta.get("source_version") or ""),
        section_id=str(meta.get("section_id") or ""),
        section_title=str(meta.get("section_title") or ""),
        page=page,
        record_id=str(meta.get("record_id") or ""),
        quote=quote,
        copyright=copyright_line,
        licence_class=str(meta.get("licence_class") or ""),
        score=score,
        chunk_id=_document_id(document),
    )


def grounding_prompt_instructions() -> str:
    """System instructions asking for the grounded JSON shape."""
    return (
        "You answer only from the provided source chunks. "
        "Respond with a single JSON object with keys "
        '"answerable" (boolean), "answer" (string), and "claims" '
        "(array of objects with chunk_id and quote). "
        "Each quote must be a short verbatim extract from its chunk. "
        "If the sources do not cover the question, set answerable to false, "
        'answer to "", and claims to []. '
        "Never invent chunk ids or quotes."
    )
