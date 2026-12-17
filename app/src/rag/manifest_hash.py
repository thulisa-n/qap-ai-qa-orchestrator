"""Print the SHA-256 of a local file.

Thulisa runs this after downloading a syllabus PDF by hand and pastes the
digest into ``app/rag_manifest/istqb_manifest.json``.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path


def sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 of a file's bytes."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main(argv: list[str] | None = None) -> int:
    """Print one digest, or a usage line on stderr."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] in {"-h", "--help"}:
        print("usage: python -m app.src.rag.manifest_hash <file>", file=sys.stderr)
        return 2
    path = Path(args[0])
    if not path.is_file():
        print(f"file not found: {path}", file=sys.stderr)
        return 1
    print(sha256_file(path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
