"""Load the fictional Markdown samples as LangChain documents."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from langchain_core.documents import Document

LICENCE_CLASS = "synthetic"


@dataclass(frozen=True)
class SampleSpec:
    """Identity of one committed synthetic document."""

    relative_path: str
    tenant_id: str
    doc_id: str
    source_name: str
    source_version: str
    source_date: str


SAMPLES: tuple[SampleSpec, ...] = (
    SampleSpec(
        "app/rag_samples/petpal/requirements.md",
        "default",
        "petpal-requirements-v2",
        "PetPal Appointments: Requirements v2",
        "v2",
        "2026-11-02",
    ),
    SampleSpec(
        "app/rag_samples/petpal/test-plan.md",
        "default",
        "petpal-test-plan-v2",
        "PetPal Appointments: Test Plan v2",
        "v2",
        "2026-11-04",
    ),
    SampleSpec(
        "app/rag_samples/petpal/bugs.md",
        "default",
        "petpal-bugs-v1",
        "PetPal Appointments: Bug Reports v1",
        "v1",
        "2026-11-18",
    ),
    SampleSpec(
        "app/rag_samples/booknook/requirements.md",
        "booknook",
        "booknook-requirements-v1",
        "BookNook: Requirements v1",
        "v1",
        "2026-10-20",
    ),
)


def repo_root() -> Path:
    """Return the repository root that contains ``app/rag_samples``."""
    return Path(__file__).resolve().parents[3]


def load_sample_documents(root: Path | None = None) -> list[Document]:
    """Read each committed sample into a LangChain document.

    ``source_file_hash`` is the SHA-256 of the file bytes. Chunk offsets later
    refer to the decoded UTF-8 text of those bytes.
    """
    base = (root or repo_root()).resolve()
    documents: list[Document] = []
    for spec in SAMPLES:
        path = base / spec.relative_path
        data = path.read_bytes()
        documents.append(
            Document(
                page_content=data.decode("utf-8"),
                metadata={
                    "tenant_id": spec.tenant_id,
                    "doc_id": spec.doc_id,
                    "source_name": spec.source_name,
                    "source_version": spec.source_version,
                    "source_date": spec.source_date,
                    "licence_class": LICENCE_CLASS,
                    "copyright_holder": "",
                    "source_file_hash": hashlib.sha256(data).hexdigest(),
                },
            )
        )
    return documents
