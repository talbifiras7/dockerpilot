"""Walk a project folder and list the files that matter for containerizing it."""

import os
from pathlib import Path

from dockerpilot.schemas.project import ProjectScan, ScannedFile
from dockerpilot.utils.security import EXCLUDED_DIRS, is_sensitive_file

# File names the scanner records: dependency manifests and lockfiles,
# existing Docker files, and common entry points.
RELEVANT_FILES: frozenset[str] = frozenset(
    {
        # Python
        "requirements.txt",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Pipfile",
        "Pipfile.lock",
        "poetry.lock",
        "uv.lock",
        # Node.js
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        # Go
        "go.mod",
        "go.sum",
        # Rust
        "Cargo.toml",
        "Cargo.lock",
        # Java
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        # Docker
        "Dockerfile",
        ".dockerignore",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
        # Entry points
        "main.py",
        "app.py",
        "index.js",
        "server.js",
        "main.go",
    }
)


def scan_project(root: Path) -> ProjectScan:
    """Return the relevant files under root, skipping excluded folders and secrets."""
    if not root.is_dir():
        raise NotADirectoryError(f"{root} is not a directory")

    files: list[ScannedFile] = []
    sensitive_count = 0
    skipped_dir_count = 0

    for folder, dirnames, filenames in os.walk(root):
        kept = [d for d in dirnames if d not in EXCLUDED_DIRS]
        skipped_dir_count += len(dirnames) - len(kept)
        # Slice assignment changes the list os.walk holds, so it never enters
        # the removed folders. Rebinding the name would not.
        dirnames[:] = kept

        for name in filenames:
            if is_sensitive_file(name):
                sensitive_count += 1
                continue
            if name in RELEVANT_FILES:
                full_path = Path(folder) / name
                files.append(
                    ScannedFile(
                        path=full_path.relative_to(root).as_posix(),
                        size=full_path.stat().st_size,
                    )
                )

    return ProjectScan(
        files=files,
        sensitive_count=sensitive_count,
        skipped_dir_count=skipped_dir_count,
    )
