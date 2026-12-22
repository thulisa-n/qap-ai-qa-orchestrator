"""Static import boundary for the read-only RAG module (v2).

The core loop stays on the raw google-genai SDK. LangChain and LangGraph
may be imported only from ``app/src/rag/``. Outside that directory, the only
allowed RAG import is ``app.src.rag.reference_lookup`` from the core loop
(``app/src/routers/jira.py`` and ``app/src/agents/``). Every other
``app.src.rag.*`` import outside ``app/src/rag/`` fails. Code under
``app/src/rag/`` may not import the core loop's routers (``app.src.routers``)
or agents (``app.src.agents``).

``torch``, ``sentence-transformers``, and ``langchain-community`` are banned
in every scanned Python file and every requirements file. Other ``langchain*``
and ``langgraph*`` distributions are allowed only in ``app/requirements-rag.txt``.
That file is optional: a tree without it passes.
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass
from pathlib import Path

CORE_LOOP = "app/src/routers/jira.py"
CORE_LOOP_AGENTS_DIR = "app/src/agents"
RAG_DIR = "app/src/rag"
RAG_REQUIREMENTS = "app/requirements-rag.txt"
RAG_MODULE = "app.src.rag"
REFERENCE_LOOKUP = "app.src.rag.reference_lookup"
CORE_LOOP_PACKAGES = ("app.src.routers", "app.src.agents")

BANNED_DISTRIBUTIONS = frozenset({"torch", "sentence-transformers", "langchain-community"})

_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        "site-packages",
        ".tox",
        "dist",
        "build",
        ".mypy_cache",
        ".ruff_cache",
    }
)

_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_SPEC = r"(?:===|==|~=|!=|<=|>=|<|>)\s*[^,\s]+"
_REQ_RE = re.compile(
    rf"^(?P<name>{_NAME})"
    rf"(?:\s*\[\s*(?P<extras>[^\]]*)\])?"
    rf"(?:\s*@\s*\S+|(?:\s*{_SPEC}(?:\s*,\s*{_SPEC})*)?)?"
    rf"\s*$"
)
_EDITABLE_RE = re.compile(r"^(?:-e|--editable)(?:\s+|=)(?P<rest>.+?)\s*$", re.IGNORECASE)
_EGG_RE = re.compile(r"[#&]egg=([A-Za-z0-9._-]+)", re.IGNORECASE)
_HASH_RE = re.compile(r"\s--hash=\S+", re.IGNORECASE)
_URL_FRAGMENTS = ("egg=", "subdirectory=")


@dataclass(frozen=True)
class BoundaryViolation:
    location: str
    line: int
    rule: str
    detail: str

    def format(self) -> str:
        return f"{self.location}:{self.line}: {self.rule}: {self.detail}"


@dataclass(frozen=True)
class BoundaryScan:
    python_files: tuple[str, ...]
    requirements_files: tuple[str, ...]
    violations: tuple[BoundaryViolation, ...]


class ImportBoundaryError(Exception):
    """Raised when a tree crosses the framework import boundary."""


def normalize_distribution_name(name: str) -> str:
    """PEP 503 normalization: lowercase, and collapse ``-_.`` runs to ``-``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirements(text: str) -> tuple[tuple[tuple[int, str], ...], tuple[tuple[int, str], ...]]:
    """Return requirement ``(line, normalized_name)`` pairs and ``(line, error)`` pairs.

    Comments, environment markers, extras, version specifiers, and direct URLs
    are not part of the distribution name. ``-r``, ``-c``, index URLs, and
    local ``-e`` paths are skipped. A VCS line with no explicit name uses
    ``#egg=``.
    """
    names: list[tuple[int, str]] = []
    errors: list[tuple[int, str]] = []
    for line_no, logical in _logical_lines(text):
        stripped = logical.strip()
        if not stripped or stripped.startswith("#"):
            continue
        prepared = _strip_marker(_strip_inline_comment(stripped)).strip()
        prepared = _HASH_RE.sub("", prepared).strip()
        if not prepared or prepared.startswith("#"):
            continue
        raw_name, skipped, error = _distribution_on_line(prepared)
        if error:
            errors.append((line_no, error))
            continue
        if skipped or raw_name is None:
            continue
        names.append((line_no, normalize_distribution_name(raw_name)))
    return tuple(names), tuple(errors)


def scan_import_boundary(repo_root: Path) -> BoundaryScan:
    """Parse imports under ``app/`` and ``evals/`` and every requirements file."""
    root = repo_root.resolve()
    python_files = _python_files(root)
    requirements_files = _requirements_files(root)
    violations: list[BoundaryViolation] = []
    for path in python_files:
        violations.extend(_python_violations(root, path))
    for path in requirements_files:
        violations.extend(_requirements_violations(root, path))
    violations.sort(key=lambda item: (item.location, item.line, item.rule, item.detail))
    return BoundaryScan(
        python_files=tuple(path.relative_to(root).as_posix() for path in python_files),
        requirements_files=tuple(path.relative_to(root).as_posix() for path in requirements_files),
        violations=tuple(violations),
    )


def enforce_import_boundary(repo_root: Path) -> None:
    """Raise ``ImportBoundaryError`` when ``scan_import_boundary`` finds a violation."""
    scan = scan_import_boundary(repo_root)
    if not scan.violations:
        return
    rendered = "\n".join(item.format() for item in scan.violations)
    raise ImportBoundaryError(
        f"Framework import boundary failed ({len(scan.violations)} violation(s)):\n{rendered}"
    )


def _python_files(repo_root: Path) -> list[Path]:
    found: list[Path] = []
    for top in ("app", "evals"):
        start = repo_root / top
        if not start.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = _kept_dirnames(dirnames)
            for filename in filenames:
                if filename.endswith(".py"):
                    found.append(Path(dirpath) / filename)
    return sorted(found)


def _requirements_files(repo_root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        rel_dir = Path(dirpath).relative_to(repo_root)
        if rel_dir.parts[:2] == ("tests", "fixtures"):
            dirnames[:] = []
            continue
        dirnames[:] = _kept_dirnames(dirnames)
        for filename in filenames:
            lowered = filename.lower()
            if lowered.startswith("requirements") and lowered.endswith(".txt"):
                found.append(Path(dirpath) / filename)
    return sorted(found)


def _kept_dirnames(dirnames: list[str]) -> list[str]:
    return [name for name in dirnames if name not in _SKIP_DIR_NAMES and not name.startswith(".")]


def _python_violations(repo_root: Path, path: Path) -> list[BoundaryViolation]:
    rel = path.relative_to(repo_root)
    location = rel.as_posix()
    try:
        source = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return [BoundaryViolation(location, 1, "unreadable-python", str(exc))]
    try:
        tree = ast.parse(source, filename=location)
    except SyntaxError as exc:
        return [BoundaryViolation(location, exc.lineno or 1, "unparsed-python", exc.msg)]

    inside_rag = location == RAG_DIR or location.startswith(RAG_DIR + "/")
    is_core_loop = _is_core_loop_path(location)
    package = ".".join(rel.parent.parts)
    violations: list[BoundaryViolation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            statements = [(alias.name, []) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_base(package, node.level or 0, node.module)
            names = [alias.name for alias in node.names]
            statements = [(base, names)]
        else:
            continue
        for base, names in statements:
            for rule, detail in _classify_import(
                base, names, inside_rag=inside_rag, is_core_loop=is_core_loop
            ):
                violations.append(BoundaryViolation(location, node.lineno, rule, detail))
    return violations


def _requirements_violations(repo_root: Path, path: Path) -> list[BoundaryViolation]:
    location = path.relative_to(repo_root).as_posix()
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return [BoundaryViolation(location, 1, "unreadable-requirements", str(exc))]
    names, errors = parse_requirements(text)
    violations = [
        BoundaryViolation(location, line_no, "unparsed-requirement", message) for line_no, message in errors
    ]
    framework_allowed = location == RAG_REQUIREMENTS
    for line_no, name in names:
        if name in BANNED_DISTRIBUTIONS:
            violations.append(BoundaryViolation(location, line_no, "banned-requirement", name))
        elif not framework_allowed and (name.startswith("langchain") or name.startswith("langgraph")):
            violations.append(BoundaryViolation(location, line_no, "framework-requirement", name))
    return violations


def _classify_import(
    base: str,
    names: list[str],
    *,
    inside_rag: bool,
    is_core_loop: bool,
) -> list[tuple[str, str]]:
    modules = _expanded_modules(base, names)
    banned = _first_banned_distribution(modules)
    if banned:
        return [("banned-import", banned)]

    rules: list[tuple[str, str]] = []
    if not inside_rag:
        framework = _first_framework_root(modules)
        if framework:
            rules.append(("framework-import", framework))
        if any(_touches_rag(module) for module in modules) and not (
            is_core_loop and _only_reference_lookup(base, names)
        ):
            detail = next(module for module in modules if _touches_rag(module))
            rules.append(("rag-import", detail))
    elif any(_is_core_surface(module) for module in modules):
        detail = next(module for module in modules if _is_core_surface(module))
        rules.append(("core-loop-import", detail))
    return rules


def _expanded_modules(base: str, names: list[str]) -> list[str]:
    modules: list[str] = []
    if base:
        modules.append(base)
    for name in names:
        if name == "*":
            continue
        modules.append(f"{base}.{name}" if base else name)
    return modules


def _resolve_base(package: str, level: int, module: str | None) -> str:
    if level <= 0:
        return module or ""
    parts = package.split(".") if package else []
    if level > len(parts):
        base_parts: list[str] = []
    else:
        base_parts = parts[: len(parts) - (level - 1)]
    if module:
        base_parts.extend(module.split("."))
    return ".".join(base_parts)


def _first_banned_distribution(modules: list[str]) -> str | None:
    for module in modules:
        root = module.split(".", 1)[0].replace("-", "_").lower()
        for distribution in BANNED_DISTRIBUTIONS:
            if root == distribution.replace("-", "_"):
                return distribution
    return None


def _first_framework_root(modules: list[str]) -> str | None:
    for module in modules:
        root = module.split(".", 1)[0].lower()
        if (
            root == "langchain"
            or root.startswith("langchain_")
            or root == "langgraph"
            or root.startswith("langgraph_")
        ):
            return root
    return None


def _touches_rag(module: str) -> bool:
    return module == RAG_MODULE or module.startswith(RAG_MODULE + ".")


def _only_reference_lookup(base: str, names: list[str]) -> bool:
    if base == REFERENCE_LOOKUP or base.startswith(REFERENCE_LOOKUP + "."):
        return True
    return base == RAG_MODULE and bool(names) and all(name == "reference_lookup" for name in names)


def _is_core_loop_path(location: str) -> bool:
    """v2: jira router and every module under ``app/src/agents/``."""
    if location == CORE_LOOP:
        return True
    return location.startswith(CORE_LOOP_AGENTS_DIR + "/") and location.endswith(".py")


def _is_core_surface(module: str) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in CORE_LOOP_PACKAGES)


def _logical_lines(text: str) -> list[tuple[int, str]]:
    logical: list[tuple[int, str]] = []
    buffer: list[str] = []
    start = 1
    for line_no, raw in enumerate(text.splitlines(), start=1):
        piece = raw.rstrip()
        if not buffer:
            start = line_no
        if piece.endswith("\\"):
            buffer.append(piece[:-1].rstrip())
            continue
        buffer.append(piece)
        logical.append((start, " ".join(buffer).strip()))
        buffer = []
    if buffer:
        logical.append((start, " ".join(buffer).strip()))
    return logical


def _strip_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    index = 0
    while index < len(line):
        char = line[index]
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            rest = line[index + 1 :]
            if any(rest.startswith(prefix) for prefix in _URL_FRAGMENTS):
                index += 1
                continue
            return line[:index]
        index += 1
    return line


def _strip_marker(line: str) -> str:
    in_single = False
    in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == ";" and not in_single and not in_double:
            return line[:index]
    return line


def _distribution_on_line(line: str) -> tuple[str | None, bool, str | None]:
    """Return ``(raw_name, skipped, error)`` for one prepared requirements line."""
    editable = _EDITABLE_RE.match(line)
    if editable:
        return _name_or_local(editable.group("rest").strip())
    if line.startswith("-"):
        return None, True, None
    name = _requirement_name(line)
    if name:
        return name, False, None
    egg = _EGG_RE.search(line)
    if egg:
        return egg.group(1), False, None
    return None, False, "unparsed requirements line"


def _name_or_local(rest: str) -> tuple[str | None, bool, str | None]:
    name = _requirement_name(rest)
    if name:
        return name, False, None
    egg = _EGG_RE.search(rest)
    if egg:
        return egg.group(1), False, None
    if "://" not in rest:
        return None, True, None
    return None, False, "unparsed editable requirement"


def _requirement_name(text: str) -> str | None:
    match = _REQ_RE.match(text.strip())
    if not match:
        return None
    return match.group("name")
