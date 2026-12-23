"""Security helpers shared by the scanner and later stages."""

from fnmatch import fnmatchcase
from pathlib import Path

import pytest

# Folder names the scanner never enters.
EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        "target",
    }
)

# File name patterns that look like secrets. Matched against the lowercased name.
SENSITIVE_PATTERNS: tuple[str, ...] = (
    ".env*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "credentials",
    "credentials.json",
    ".npmrc",
    ".pypirc",
    ".netrc",
)


def is_sensitive_file(name: str) -> bool:
    """Return True when a file name looks like a secret."""
    lowered = name.lower()
    return any(fnmatchcase(lowered, pattern) for pattern in SENSITIVE_PATTERNS)


def resolve_inside_root(root: Path, candidate: Path) -> Path:
    """Return the resolved path of candidate under root.

    Raises ValueError if the result, after removing ``..`` and following
    symlinks, falls outside root.
    """
    resolved_root = root.resolve()
    resolved = (root / candidate).resolve()
    # Compare path parts, not strings: "/home/app-secrets".startswith("/home/app")
    # is True, but that folder is not inside /home/app.
    if not resolved.is_relative_to(resolved_root):
        raise ValueError(f"Path {candidate} is outside the project root {resolved_root}")
    return resolved

