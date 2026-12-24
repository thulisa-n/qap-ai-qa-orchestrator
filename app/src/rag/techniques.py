"""Technique-suggestion prompt parsing and citation mapping.

Reuses the answer-graph grounding check and quote limits. The model returns
suggestions with per-suggestion claims; claims are flattened for grounding,
then mapped back onto verified citations.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from langchain_core.documents import Document

from app.src.rag.grounding import (
    Claim,
    GroundingOutcome,
    ModelAnswer,
    apply_quote_limits,
    check_grounding,
)
from app.src.rag.result import Citation, TechniqueSuggestion

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)


@dataclass
class ParsedTechniqueSuggestion:
    technique: str
    why_relevant: str
    claims: list[Claim] = field(default_factory=list)


@dataclass
class TechniqueModelAnswer:
    answerable: bool
    suggestions: list[ParsedTechniqueSuggestion] = field(default_factory=list)


def technique_prompt_instructions(*, max_suggestions: int) -> str:
    """System instructions for the technique-suggestion JSON shape."""
    return (
        "You suggest test techniques only from the provided reference chunks. "
        "Respond with a single JSON object with keys "
        '"answerable" (boolean) and "suggestions" (array). '
        "Each suggestion object has technique (string), whyRelevant (string), "
        "and claims (array of objects with chunk_id and quote). "
        f"Return at most {max_suggestions} suggestions. "
        "Each quote must be a short non-empty verbatim extract from its chunk. "
        'Do not emit claims with an empty "quote" value; include only claims '
        "backed by a non-empty verbatim quote from the provided chunks. "
        "If the sources do not cover the target, set answerable to false and "
        'suggestions to []. Never invent chunk ids, quotes, or techniques '
        "that the sources do not support. Never search code, tickets, or "
        "generated test artifacts."
    )


def build_technique_question(target_type: str, details: str | None) -> str:
    """Build the retrieval/answer question from the public inputs."""
    cleaned_target = (target_type or "").strip()
    cleaned_details = (details or "").strip()
    parts = [
        "Suggest relevant test techniques for this proof-of-concept or feature target.",
        f"Target type: {cleaned_target}",
    ]
    if cleaned_details:
        parts.append(f"Details: {cleaned_details}")
    parts.append(
        "Only use the reference library. Cite every technique with a short "
        "verbatim quote from a retrieved chunk."
    )
    return "\n".join(parts)


def parse_technique_model_answer(raw: str) -> TechniqueModelAnswer:
    """Parse the model's technique JSON payload."""
    text = (raw or "").strip()
    text = _JSON_FENCE.sub("", text).strip()
    if not text:
        raise ValueError("Model returned an empty technique payload.")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"Technique answer is not JSON: {exc}") from exc
        try:
            payload = json.loads(text[start : end + 1])
        except json.JSONDecodeError as inner:
            raise ValueError(f"Technique answer is not JSON: {inner}") from inner
    if not isinstance(payload, dict):
        raise ValueError("Technique answer JSON must be an object.")
    answerable = bool(payload.get("answerable"))
    raw_suggestions = payload.get("suggestions") or []
    if not isinstance(raw_suggestions, list):
        raise ValueError("Technique suggestions must be a list.")
    suggestions: list[ParsedTechniqueSuggestion] = []
    for item in raw_suggestions:
        if not isinstance(item, dict):
            raise ValueError("Each suggestion must be an object.")
        technique = item.get("technique") or item.get("name") or ""
        why = item.get("whyRelevant") or item.get("why_relevant") or ""
        if not isinstance(technique, str) or not technique.strip():
            raise ValueError("Each suggestion needs a technique name.")
        if not isinstance(why, str):
            raise ValueError("Each suggestion whyRelevant must be a string.")
        raw_claims = item.get("claims") or item.get("citations") or []
        if not isinstance(raw_claims, list):
            raise ValueError("Each suggestion claims must be a list.")
        claims: list[Claim] = []
        for claim in raw_claims:
            if not isinstance(claim, dict):
                raise ValueError("Each claim must be an object.")
            chunk_id = claim.get("chunk_id") or claim.get("chunkId") or claim.get("id")
            quote = claim.get("quote") or claim.get("text") or ""
            if not isinstance(chunk_id, str) or not chunk_id.strip():
                raise ValueError("Each claim needs a chunk_id.")
            if not isinstance(quote, str):
                raise ValueError("Each claim quote must be a string.")
            claims.append(Claim(chunk_id=chunk_id.strip(), quote=quote))
        suggestions.append(
            ParsedTechniqueSuggestion(
                technique=technique.strip(),
                why_relevant=why.strip(),
                claims=claims,
            )
        )
    return TechniqueModelAnswer(answerable=answerable, suggestions=suggestions)


def technique_to_model_answer(parsed: TechniqueModelAnswer) -> ModelAnswer:
    """Flatten suggestion claims into the shared grounding ModelAnswer shape."""
    claims: list[Claim] = []
    for suggestion in parsed.suggestions:
        claims.extend(suggestion.claims)
    # Grounding requires a non-empty answer string when answerable.
    if parsed.answerable and parsed.suggestions:
        answer = "; ".join(
            f"{item.technique}: {item.why_relevant}" for item in parsed.suggestions
        )
    else:
        answer = ""
    return ModelAnswer(answerable=parsed.answerable, answer=answer, claims=claims)


def ground_technique_answer(
    parsed: TechniqueModelAnswer,
    documents: Sequence[Document],
    *,
    max_suggestions: int,
) -> tuple[GroundingOutcome, tuple[TechniqueSuggestion, ...]]:
    """Run grounding + quote limits and rebuild cited suggestions."""
    flat = technique_to_model_answer(parsed)
    outcome = check_grounding(flat, documents)
    if not outcome.ok:
        return outcome, ()

    limited = apply_quote_limits(outcome.answer or "", outcome.citations, documents)
    if not limited.ok:
        return limited, ()

    by_chunk: dict[str, Citation] = {
        citation.chunk_id: citation for citation in limited.citations if citation.chunk_id
    }
    # Preserve citation id order from the flattened list for stable C1..Cn labels.
    ordered = list(limited.citations)
    by_chunk_ordered: dict[str, Citation] = {}
    for citation in ordered:
        if citation.chunk_id and citation.chunk_id not in by_chunk_ordered:
            by_chunk_ordered[citation.chunk_id] = citation

    built: list[TechniqueSuggestion] = []
    for suggestion in parsed.suggestions[: max(1, max_suggestions)]:
        mapped: list[Citation] = []
        for claim in suggestion.claims:
            citation = by_chunk_ordered.get(claim.chunk_id) or by_chunk.get(claim.chunk_id)
            if citation is None:
                return (
                    GroundingOutcome(
                        ok=False,
                        refusal_reason="ungrounded_answer",
                        answer=None,
                        citations=(),
                        detail=f"Missing citation for chunk {claim.chunk_id!r}.",
                    ),
                    (),
                )
            # Prefer the verified (possibly trimmed) quote for this chunk.
            mapped.append(citation)
        if not mapped:
            return (
                GroundingOutcome(
                    ok=False,
                    refusal_reason="ungrounded_answer",
                    answer=None,
                    citations=(),
                    detail="Suggestion has no verified citations.",
                ),
                (),
            )
        built.append(
            TechniqueSuggestion(
                technique=suggestion.technique,
                why_relevant=suggestion.why_relevant,
                citations=tuple(mapped),
            )
        )

    if not built:
        return (
            GroundingOutcome(
                ok=False,
                refusal_reason="ungrounded_answer",
                answer=None,
                citations=(),
                detail="No grounded suggestions remained.",
            ),
            (),
        )
    return limited, tuple(built)


def offline_technique_payload(
    documents: Sequence[Document],
    *,
    max_suggestions: int = 3,
    answerable: bool = True,
) -> str:
    """Deterministic technique JSON used by the offline stub chat."""
    if not answerable or not documents:
        return json.dumps({"answerable": False, "suggestions": []})
    # Prefer chunks that carry section or record metadata for citation tests.
    ranked = sorted(
        documents,
        key=lambda document: (
            0
            if (
                str(document.metadata.get("section_id") or "").strip()
                or str(document.metadata.get("record_id") or "").strip()
            )
            else 1,
            -float(document.metadata.get("vector_score") or document.metadata.get("score") or 0.0),
        ),
    )
    suggestions: list[dict[str, Any]] = []
    seen_techniques: set[str] = set()
    for document in ranked:
        if len(suggestions) >= max_suggestions:
            break
        chunk_id = str(document.metadata.get("id") or document.id or "")
        body = (document.page_content or "").strip()
        quote = body[:120].strip()
        section_id = str(document.metadata.get("section_id") or "").strip()
        section_title = str(document.metadata.get("section_title") or "").strip()
        record_id = str(document.metadata.get("record_id") or "").strip()
        if not chunk_id or len(quote) < 8:
            continue
        # Skip whole-section quotes: licensed_reference grounding refuses them.
        if quote == body:
            continue
        if not (section_id or section_title or record_id):
            continue
        technique = _technique_label_for(document)
        if technique in seen_techniques:
            continue
        seen_techniques.add(technique)
        label = section_title or section_id or record_id or "reference section"
        suggestions.append(
            {
                "technique": technique,
                "whyRelevant": f"The reference notes on {label} support this approach for the target.",
                "claims": [{"chunk_id": chunk_id, "quote": quote}],
            }
        )
    if not suggestions:
        return json.dumps({"answerable": False, "suggestions": []})
    return json.dumps({"answerable": True, "suggestions": suggestions})


def _technique_label_for(document: Document) -> str:
    """Label from the synthetic stand-in section titles (not syllabus names)."""
    title = str(document.metadata.get("section_title") or "").lower()
    record = str(document.metadata.get("record_id") or "").upper()
    text = f"{title} {document.page_content[:80]}".lower()
    if "boundary" in text or "edge" in text or "4.3" in record:
        return "Boundary probes"
    if "decision" in text or "combin" in text or "4.4" in record or "C.2" in record:
        return "Decision tables"
    if (
        "state" in text
        or "transition" in text
        or "lifecycle" in text
        or "4.5" in record
        or "C.3" in record
    ):
        return "State moves"
    if "partition" in text or "equivalence" in text or "band" in text or "4.2" in record:
        return "Equivalence groups"
    return "Equivalence groups"
