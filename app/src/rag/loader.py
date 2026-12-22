"""Load the fictional Markdown samples as LangChain documents."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from langchain_core.documents import Document

LICENCE_CLASS = "synthetic"
MAX_SAMPLE_FILE_BYTES = 2_000_000


class LoaderError(ValueError):
    """Raised when a sample path is unsafe or oversized."""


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

# Synthetic stand-in reference docs for offline technique tests. Original
# wording only; never real syllabus text. Indexed as licensed_reference so
# quote limits apply, under the istqb-reference tenant.
REFERENCE_STANDIN_LICENCE = "licensed_reference"
REFERENCE_STANDIN_TENANT = "istqb-reference"
REFERENCE_STANDIN_COPYRIGHT = "Synthetic Stand-in Authors"

REFERENCE_STANDIN_SAMPLES: tuple[SampleSpec, ...] = (
    SampleSpec(
        "app/rag_samples/reference-standin/technique-guide.md",
        REFERENCE_STANDIN_TENANT,
        "technique-standin-guide-v1",
        "Synthetic Technique Stand-in Guide",
        "v1.0",
        "2026-12-01",
    ),
    SampleSpec(
        "app/rag_samples/reference-standin/technique-catalog.md",
        REFERENCE_STANDIN_TENANT,
        "technique-standin-catalog-v1",
        "Synthetic Technique Catalog Stand-in",
        "v1.0",
        "2026-12-01",
    ),
)


def repo_root() -> Path:
    """Return the repository root that contains ``app/rag_samples``."""
    return Path(__file__).resolve().parents[3]


def load_sample_documents(root: Path | None = None) -> list[Document]:
    """Read each committed sample into a LangChain document.

    ``source_file_hash`` is the SHA-256 of the file bytes. Chunk offsets later
    refer to the decoded UTF-8 text of those bytes. Symlinks are rejected so a
    planted link cannot pull unexpected content into the index.
    """
    return _load_specs(SAMPLES, licence_class=LICENCE_CLASS, root=root)


def load_reference_standin_documents(root: Path | None = None) -> list[Document]:
    """Read the synthetic stand-in reference corpus (original wording only)."""
    return _load_specs(
        REFERENCE_STANDIN_SAMPLES,
        licence_class=REFERENCE_STANDIN_LICENCE,
        copyright_holder=REFERENCE_STANDIN_COPYRIGHT,
        root=root,
    )


def _load_specs(
    specs: tuple[SampleSpec, ...],
    *,
    licence_class: str,
    copyright_holder: str = "",
    root: Path | None = None,
) -> list[Document]:
    base = (root or repo_root()).resolve()
    documents: list[Document] = []
    for spec in specs:
        path = base / spec.relative_path
        data = read_file_bytes(path, max_bytes=MAX_SAMPLE_FILE_BYTES)
        documents.append(
            Document(
                page_content=data.decode("utf-8"),
                metadata={
                    "tenant_id": spec.tenant_id,
                    "doc_id": spec.doc_id,
                    "source_name": spec.source_name,
                    "source_version": spec.source_version,
                    "source_date": spec.source_date,
                    "licence_class": licence_class,
                    "copyright_holder": copyright_holder,
                    "source_file_hash": hashlib.sha256(data).hexdigest(),
                },
            )
        )
    return documents


def iter_files(root: Path, *, suffixes: frozenset[str] | None = None) -> list[Path]:
    """Walk ``root`` without following symlinks and return regular files.

    Directory or file symlinks are skipped. Optional ``suffixes`` filters by
    lower-cased file extension (including the leading dot).
    """
    base = root
    if not base.is_dir() or base.is_symlink():
        raise LoaderError(f"refusing to walk non-directory or symlink path: {base}")
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        current = Path(dirpath)
        # Drop symlink directories so os.walk never descends into them.
        dirnames[:] = sorted(
            name for name in dirnames if not (current / name).is_symlink()
        )
        for name in sorted(filenames):
            path = current / name
            if path.is_symlink() or not path.is_file():
                continue
            if suffixes is not None and path.suffix.lower() not in suffixes:
                continue
            found.append(path)
    return found


def read_file_bytes(path: Path, *, max_bytes: int) -> bytes:
    """Read a regular file, rejecting symlinks and oversized inputs."""
    if path.is_symlink():
        raise LoaderError(f"refusing to follow symlink: {path}")
    if not path.exists():
        raise LoaderError(f"file not found: {path}")
    if not path.is_file():
        raise LoaderError(f"not a regular file: {path}")
    size = path.stat().st_size
    if size > max_bytes:
        raise LoaderError(
            f"file exceeds size limit of {max_bytes} bytes ({size} bytes): {path}"
        )
    return path.read_bytes()
