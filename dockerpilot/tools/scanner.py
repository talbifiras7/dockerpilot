"""Walk a project folder and list the files that matter for containerizing it.

The scanner looks at file names and sizes only. It never opens a file.
"""

import os
from pathlib import Path

from dockerpilot.schemas.agent import ToolResult
from dockerpilot.schemas.project import ProjectScan, ScannedFile
from dockerpilot.tools.registry import Tool, ToolArgs, ToolContext
from dockerpilot.utils.security import EXCLUDED_DIRS, is_env_file, is_sensitive_file

MAX_FILE_SIZE = 1_000_000  # bytes; bigger relevant files are counted, not listed
MAX_DEPTH = 6  # folder levels below the project root
MAX_FILES = 5_000  # file names looked at, relevant or not

PYTHON_FILES = frozenset(
    {
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Pipfile",
        "Pipfile.lock",
        "poetry.lock",
        "uv.lock",
        ".python-version",
    }
)

NODE_FILES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "bun.lockb",
        ".nvmrc",
        ".node-version",
    }
)

JAVA_FILES = frozenset(
    {
        "pom.xml",
        "mvnw",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
        "gradlew",
    }
)

GO_FILES = frozenset({"go.mod", "go.sum", "go.work"})

DOCKER_FILES = frozenset(
    {
        "Dockerfile",
        ".dockerignore",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)

ENTRY_POINT_FILES = frozenset(
    {
        # Python
        "main.py",
        "app.py",
        "server.py",
        "run.py",
        "wsgi.py",
        "asgi.py",
        "manage.py",
        "__main__.py",
        # Node.js
        "index.js",
        "server.js",
        "app.js",
        "main.js",
        "index.mjs",
        "server.mjs",
        "index.ts",
        "server.ts",
        "main.ts",
        # Go
        "main.go",
    }
)

OTHER_FILES = frozenset({"README.md", "Procfile"})

RELEVANT_FILES: frozenset[str] = (
    PYTHON_FILES | NODE_FILES | JAVA_FILES | GO_FILES | DOCKER_FILES | ENTRY_POINT_FILES | OTHER_FILES
)


def _is_link(path: Path) -> bool:
    """Return True for a symlink, or a Windows junction, which acts like one."""
    is_junction = getattr(os.path, "isjunction", None)  # Python 3.12 and later
    return os.path.islink(path) or bool(is_junction and is_junction(path))


def scan_project(
    root: Path,
    *,
    max_depth: int = MAX_DEPTH,
    max_files: int = MAX_FILES,
    max_file_size: int = MAX_FILE_SIZE,
) -> ProjectScan:
    """Return the relevant files under root, skipping excluded folders and secrets.

    Sensitive files are only counted: their names never leave this function.
    """
    if not root.is_dir():
        raise NotADirectoryError(f"{root} is not a directory")

    files: list[ScannedFile] = []
    sensitive_count = 0
    env_file_count = 0
    skipped_dir_count = 0
    symlink_count = 0
    oversized_count = 0
    files_seen = 0
    reasons: list[str] = []

    def note_unreadable(error: OSError) -> None:
        reason = "a folder could not be read"
        if reason not in reasons:
            reasons.append(reason)

    file_limit_hit = False
    # followlinks=False is the default; it is written out because it matters.
    for folder, dirnames, filenames in os.walk(root, onerror=note_unreadable, followlinks=False):
        folder_path = Path(folder)
        depth = len(folder_path.relative_to(root).parts)

        kept = []
        for name in dirnames:
            if name in EXCLUDED_DIRS:
                skipped_dir_count += 1
            elif _is_link(folder_path / name):
                symlink_count += 1
            else:
                kept.append(name)
        if depth >= max_depth and kept:
            reason = f"the depth limit of {max_depth} folder levels was reached"
            if reason not in reasons:
                reasons.append(reason)
            kept = []
        # Slice assignment changes the list os.walk holds, so it never enters
        # the removed folders. Rebinding the name would not. Sorting makes the
        # order the same on every system.
        dirnames[:] = sorted(kept)

        for name in sorted(filenames):
            if files_seen >= max_files:
                file_limit_hit = True
                break
            files_seen += 1

            if is_sensitive_file(name):
                sensitive_count += 1
                if is_env_file(name):
                    env_file_count += 1
                continue

            full_path = folder_path / name
            if _is_link(full_path):
                symlink_count += 1
                continue
            if name not in RELEVANT_FILES:
                continue

            try:
                size = full_path.lstat().st_size
            except OSError:
                note_unreadable(OSError())
                continue
            if size > max_file_size:
                oversized_count += 1
                continue

            files.append(ScannedFile(path=full_path.relative_to(root).as_posix(), size=size))

        if file_limit_hit:
            reasons.append(f"the limit of {max_files} files was reached")
            break

    return ProjectScan(
        files=files,
        sensitive_count=sensitive_count,
        env_file_count=env_file_count,
        skipped_dir_count=skipped_dir_count,
        symlink_count=symlink_count,
        oversized_count=oversized_count,
        files_seen=files_seen,
        truncated=bool(reasons),
        truncation_reasons=reasons,
    )


# The scan_project tool the agent calls.

MAX_FILES_FOR_MODEL = 80


class ScanArgs(ToolArgs):
    """scan_project takes no arguments besides the reason."""


def run_scan_tool(args: ScanArgs, context: ToolContext) -> ToolResult:
    scan = scan_project(context.settings.project_root)
    context.state.scan = scan
    paths = [file.path for file in scan.files]
    summary = f"Found {len(paths)} relevant files; {scan.sensitive_count} sensitive files were counted, not read"
    if scan.truncated:
        summary += " (scan incomplete)"
    return ToolResult(
        ok=True,
        summary=summary,
        data={
            "relevant_files": paths[:MAX_FILES_FOR_MODEL],
            "more_relevant_files": max(0, len(paths) - MAX_FILES_FOR_MODEL),
            "sensitive_files_not_read": scan.sensitive_count,
            "symlinks_not_followed": scan.symlink_count,
            "truncated": scan.truncated,
            "truncation_reasons": scan.truncation_reasons,
        },
    )


SCAN_TOOL = Tool(
    name="scan_project",
    description=(
        "List the project's relevant files (manifests, lockfiles, Docker files, entry points) "
        "by name and size. Opens no file. Sensitive files are only counted."
    ),
    args_model=ScanArgs,
    run=run_scan_tool,
)
