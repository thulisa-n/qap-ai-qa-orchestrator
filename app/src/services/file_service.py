from pathlib import Path

from app.src.schemas import FileItem


def write_playwright_files(files: list[FileItem]) -> list[str]:
    # Write generated specs to the root Playwright project used by CI and local runs.
    base_dir = (Path(__file__).resolve().parents[3] / "playwright-tests").resolve()
    created_files: list[str] = []

    for file_item in files:
        path = (base_dir / file_item.path).resolve()
        # Defense-in-depth against path traversal even after schema validation.
        # is_relative_to blocks sibling-prefix bypasses (base_dir vs base_dir_evil).
        if not path.is_relative_to(base_dir):
            raise ValueError("Resolved path escapes playwright-tests directory")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(file_item.content, encoding="utf-8")
        created_files.append(str(path))

    return created_files
