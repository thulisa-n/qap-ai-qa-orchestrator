"""The framework import boundary fails on planted fixtures and passes on this tree.

Fixtures live under ``tests/fixtures/import_boundary/``, outside ``app/`` and
``evals/``. The guard parses them with ``ast`` after copying one fixture into
a temporary tree. It never imports those modules.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from import_boundary import (
    ImportBoundaryError,
    enforce_import_boundary,
    parse_requirements,
    scan_import_boundary,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "import_boundary"

# (fixture file, virtual path inside the temporary tree, expected (rule, detail) pairs)
FAIL_CASES = [
    (
        "outside_import_langchain.py",
        "app/src/services/evil.py",
        frozenset({("framework-import", "langchain")}),
    ),
    (
        "outside_from_langchain_core.py",
        "app/src/agents/critic_agent.py",
        frozenset({("framework-import", "langchain_core")}),
    ),
    (
        "outside_import_langgraph.py",
        "evals/assertions.py",
        frozenset({("framework-import", "langgraph")}),
    ),
    (
        "outside_from_langgraph.py",
        "app/src/routers/generation.py",
        frozenset({("framework-import", "langgraph")}),
    ),
    (
        "outside_import_rag_package.py",
        "app/src/services/llm_service.py",
        frozenset({("rag-import", "app.src.rag")}),
    ),
    (
        "outside_from_rag_submodule.py",
        "app/src/governance/engine.py",
        frozenset({("rag-import", "app.src.rag.retriever")}),
    ),
    (
        "outside_from_parent_import_rag.py",
        "app/src/services/evil.py",
        frozenset({("rag-import", "app.src.rag")}),
    ),
    (
        "outside_relative_rag_package.py",
        "app/src/services/file_service.py",
        frozenset({("rag-import", "app.src.rag")}),
    ),
    (
        "outside_relative_rag_submodule.py",
        "app/src/domain/pki_adapter.py",
        frozenset({("rag-import", "app.src.rag.retriever")}),
    ),
    (
        "non_core_absolute_reference_lookup.py",
        "app/src/routers/dashboard.py",
        frozenset({("rag-import", "app.src.rag.reference_lookup")}),
    ),
    (
        "non_core_relative_reference_lookup.py",
        "app/src/services/job_service.py",
        frozenset({("rag-import", "app.src.rag.reference_lookup")}),
    ),
    (
        "core_loop_imports_other_rag.py",
        "app/src/routers/jira.py",
        frozenset({("rag-import", "app.src.rag.retriever")}),
    ),
    (
        "core_loop_imports_other_rag.py",
        "app/src/agents/critic_agent.py",
        frozenset({("rag-import", "app.src.rag.retriever")}),
    ),
    (
        "core_loop_imports_mixed_rag_names.py",
        "app/src/routers/jira.py",
        frozenset({("rag-import", "app.src.rag")}),
    ),
    (
        "core_loop_imports_mixed_rag_names.py",
        "app/src/agents/validator_agent.py",
        frozenset({("rag-import", "app.src.rag")}),
    ),
    (
        "rag_imports_router_absolute.py",
        "app/src/rag/reference_lookup.py",
        frozenset({("core-loop-import", "app.src.routers.jira")}),
    ),
    (
        "rag_imports_agent_absolute.py",
        "app/src/rag/index.py",
        frozenset({("core-loop-import", "app.src.agents.critic_agent")}),
    ),
    (
        "rag_imports_router_relative.py",
        "app/src/rag/lookup.py",
        frozenset({("core-loop-import", "app.src.routers.jira")}),
    ),
    (
        "rag_imports_agent_relative.py",
        "app/src/rag/lookup.py",
        frozenset({("core-loop-import", "app.src.agents.validator_agent")}),
    ),
    (
        "rag_imports_routers_package.py",
        "app/src/rag/pipeline.py",
        frozenset({("core-loop-import", "app.src.routers")}),
    ),
    (
        "rag_nested_relative_agent.py",
        "app/src/rag/sub/embed.py",
        frozenset({("core-loop-import", "app.src.agents.critic_agent")}),
    ),
    (
        "rag_imports_torch.py",
        "app/src/rag/embed.py",
        frozenset({("banned-import", "torch")}),
    ),
    (
        "outside_sentence_transformers.py",
        "evals/gemini_eval_provider.py",
        frozenset({("banned-import", "sentence-transformers")}),
    ),
    (
        "rag_imports_langchain_community.py",
        "app/src/rag/store.py",
        frozenset({("banned-import", "langchain-community")}),
    ),
    (
        "requirements_langchain_extras.txt",
        "requirements.txt",
        frozenset({("framework-requirement", "langchain")}),
    ),
    (
        "requirements_langgraph_specifier.txt",
        "app/requirements-dev.txt",
        frozenset({("framework-requirement", "langgraph")}),
    ),
    (
        "requirements_normalized_langchain_core.txt",
        "requirements-extra.txt",
        frozenset({("framework-requirement", "langchain-core")}),
    ),
    (
        "requirements_langgraph_checkpoint.txt",
        "docs/requirements.txt",
        frozenset({("framework-requirement", "langgraph-checkpoint")}),
    ),
    (
        "requirements_langchain_url.txt",
        "requirements.txt",
        frozenset({("framework-requirement", "langchain")}),
    ),
    (
        "requirements_editable_egg.txt",
        "requirements.txt",
        frozenset({("framework-requirement", "langchain")}),
    ),
    (
        "requirements_torch_in_rag_file.txt",
        "app/requirements-rag.txt",
        frozenset({("banned-requirement", "torch")}),
    ),
    (
        "requirements_sentence_transformers.txt",
        "requirements-dev.txt",
        frozenset({("banned-requirement", "sentence-transformers")}),
    ),
    (
        "requirements_community_in_rag_file.txt",
        "app/requirements-rag.txt",
        frozenset({("banned-requirement", "langchain-community")}),
    ),
]

PASS_CASES = [
    ("core_loop_reference_lookup.py", "app/src/routers/jira.py"),
    ("core_loop_reference_lookup.py", "app/src/agents/critic_agent.py"),
    ("rag_allows_frameworks.py", "app/src/rag/pipeline.py"),
    ("requirements_rag_allows_frameworks.txt", "app/requirements-rag.txt"),
    ("requirements_comments_markers_and_lookalikes.txt", "app/requirements.txt"),
]


def _materialise(tmp_path: Path, fixture_name: str, virtual_path: str) -> Path:
    source = FIXTURES / fixture_name
    destination = tmp_path / virtual_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(source.read_bytes())
    return tmp_path


@pytest.mark.parametrize(
    ("fixture_name", "virtual_path", "expected"),
    FAIL_CASES,
    ids=[f"{case[0].rsplit('.', 1)[0]}@{case[1]}" for case in FAIL_CASES],
)
def test_import_boundary_fails_on_planted_fixture(tmp_path, fixture_name, virtual_path, expected):
    root = _materialise(tmp_path, fixture_name, virtual_path)
    scan = scan_import_boundary(root)
    assert virtual_path in scan.python_files or virtual_path in scan.requirements_files
    assert {(item.rule, item.detail) for item in scan.violations} == expected
    assert all(item.location == virtual_path for item in scan.violations)
    with pytest.raises(ImportBoundaryError):
        enforce_import_boundary(root)


@pytest.mark.parametrize(
    ("fixture_name", "virtual_path"),
    PASS_CASES,
    ids=[f"{case[0].rsplit('.', 1)[0]}@{case[1]}" for case in PASS_CASES],
)
def test_import_boundary_allows_documented_exceptions(tmp_path, fixture_name, virtual_path):
    root = _materialise(tmp_path, fixture_name, virtual_path)
    scan = scan_import_boundary(root)
    assert virtual_path in scan.python_files or virtual_path in scan.requirements_files
    assert scan.violations == ()
    enforce_import_boundary(root)


def test_import_boundary_passes_on_current_tree():
    scan = scan_import_boundary(REPO_ROOT)
    assert scan.python_files
    assert all(path.startswith(("app/", "evals/")) for path in scan.python_files)
    assert "app/src/routers/jira.py" in scan.python_files
    assert "app/src/agents/critic_agent.py" in scan.python_files
    assert "app/src/services/llm_service.py" in scan.python_files
    assert "app/tests/import_boundary.py" in scan.python_files
    assert "evals/assertions.py" in scan.python_files
    assert scan.requirements_files == (
        "app/requirements-rag.txt",
        "app/requirements.txt",
    )
    assert (REPO_ROOT / "app" / "requirements-rag.txt").is_file()
    assert scan.violations == ()
    enforce_import_boundary(REPO_ROOT)


def test_planted_fixtures_stay_outside_the_scan_roots():
    assert FIXTURES.is_dir()
    planted = sorted(path.name for path in FIXTURES.iterdir())
    assert planted
    assert FIXTURES.relative_to(REPO_ROOT).parts[:2] == ("tests", "fixtures")
    for name in planted:
        assert not name.startswith("test_")
        assert not name.endswith("_test.py")


def test_requirement_parser_reads_names_not_comments_extras_or_markers():
    text = """
# langchain==9.9.9
fastapi[standard]==0.165.0  # mentions langchain
LangChain_Core[community]>=0.3,<0.4 ; extra == "torch"
sentence_transformers==3.0
some-lib @ git+https://example.com/langchain.git#egg=langchain
langchain>=0.2,\\
<0.4
-r other.txt
--index-url https://pypi.org/simple
-e .
-e git+https://github.com/example/langchain.git#egg=LangGraph.Checkpoint
"""
    names, errors = parse_requirements(text)
    assert errors == ()
    assert [name for _, name in names] == [
        "fastapi",
        "langchain-core",
        "sentence-transformers",
        "some-lib",
        "langchain",
        "langgraph-checkpoint",
    ]


def test_requirement_parser_reads_checked_in_requirements():
    text = (REPO_ROOT / "app" / "requirements.txt").read_text(encoding="utf-8")
    names, errors = parse_requirements(text)
    assert errors == ()
    assert [name for _, name in names] == [
        "fastapi",
        "opentelemetry-api",
        "uvicorn",
        "pydantic",
        "google-genai",
        "python-dotenv",
        "requests",
        "pytest",
        "boto3",
    ]
