"""The one place where dockerpilot reads a project file.

Only allowlisted manifest names can be read, never a sensitive file, never
through a symlink, never outside the project, and never more than
MAX_READ_BYTES.
"""

import os
from pathlib import Path, PurePosixPath

from dockerpilot.errors import DockerPilotError
from dockerpilot.utils.security import is_sensitive_file, resolve_inside_root

MAX_READ_BYTES = 1_000_000

# File names dockerpilot may open. Lockfiles are left out: they are large and
# their names alone are enough evidence.
READABLE_FILES: frozenset[str] = frozenset(
    {
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        "Pipfile",
        ".python-version",
        "package.json",
        ".nvmrc",
        ".node-version",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
        "Procfile",
        "Dockerfile",
        ".dockerignore",
    }
)


class FileAccessError(DockerPilotError):
    """A file could not be read under dockerpilot's rules."""


def is_link(path: Path) -> bool:
    """Return True for a symlink, or a Windows junction, which acts like one."""
    is_junction = getattr(os.path, "isjunction", None)  # Python 3.12 and later
    return os.path.islink(path) or bool(is_junction and is_junction(path))


def read_project_file(root: Path, relative_path: str, max_bytes: int = MAX_READ_BYTES) -> str:
    """Return the text of an allowlisted file inside root.

    relative_path uses forward slashes, as the scanner reports it.
    Raises FileAccessError when any rule is broken.
    """
    relative = PurePosixPath(relative_path)
    name = relative.name
    if name not in READABLE_FILES or is_sensitive_file(name):
        raise FileAccessError(f"{relative_path} is not a file dockerpilot may read")
    if relative.is_absolute() or ".." in relative.parts:
        raise FileAccessError(f"{relative_path} is not a plain path inside the project")

    # Refuse a symlink anywhere on the way, not only at the end.
    current = root
    for part in relative.parts:
        current = current / part
        if is_link(current):
            raise FileAccessError(f"{relative_path} goes through a symlink, which dockerpilot does not follow")

    try:
        resolved = resolve_inside_root(root, Path(*relative.parts))
    except ValueError as error:
        raise FileAccessError(str(error)) from error

    # O_NOFOLLOW (Linux, macOS) refuses a symlink created after the check above.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(resolved, flags)
    except OSError as error:
        raise FileAccessError(f"{relative_path} could not be opened: {error.strerror}") from error
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise FileAccessError(f"{relative_path} is larger than {max_bytes} bytes")
    return data.decode("utf-8", errors="replace")
