"""Security helpers shared by the scanner and later stages."""

import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from rich.markup import escape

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
        ".gradle",
        ".idea",
        ".mypy_cache",
        ".pytest_cache",
        ".tox",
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
    "gradle.properties",
)


def is_sensitive_file(name: str) -> bool:
    """Return True when a file name looks like a secret."""
    lowered = name.lower()
    return any(fnmatchcase(lowered, pattern) for pattern in SENSITIVE_PATTERNS)


def is_env_file(name: str) -> bool:
    """Return True for .env, .env.local and similar files."""
    return fnmatchcase(name.lower(), ".env*")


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


# user:password@ in a URL, for example https://user:token@example.com/repo.git
_URL_CREDENTIALS = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)[^/\s@]+@")

# Patterns for secrets that can appear in free text such as build output.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # KEY=value or KEY: value where the key name says it is a secret.
    re.compile(
        r"(?i)\b([A-Z0-9_.\-]*(?:password|passwd|secret|token|api[_\-]?key|access[_\-]?key|authorization|credential)[A-Z0-9_.\-]*)"
        r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s\"',;]+)"
    ),
    re.compile(r"(?i)\b(bearer)(\s+)([A-Za-z0-9\-._~+/]+=*)"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)"),
)

REDACTED = "[REDACTED]"


def redact_url_credentials(text: str) -> str:
    """Remove user names and passwords from URLs in text."""
    return _URL_CREDENTIALS.sub(lambda match: match.group("scheme"), text)


def redact_secrets(text: str) -> str:
    """Remove URL credentials and values that look like secrets from text."""
    text = redact_url_credentials(text)
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 3:
            text = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
        else:
            text = pattern.sub(REDACTED, text)
    return text


MAX_LOG_TEXT = 200


def clean_for_log(value: Any) -> Any:
    """Return value with secrets redacted and long text shortened, for the tool-call log."""
    if isinstance(value, str):
        cleaned = redact_secrets(value)
        return cleaned if len(cleaned) <= MAX_LOG_TEXT else cleaned[:MAX_LOG_TEXT] + "..."
    if isinstance(value, dict):
        return {str(key): clean_for_log(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [clean_for_log(item) for item in value]
    if isinstance(value, bool | int | float) or value is None:
        return value
    return clean_for_log(str(value))


_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def safe_text(text: str) -> str:
    """Make untrusted text safe to print with Rich.

    Escapes Rich markup such as [red] and replaces control characters, which
    could otherwise move the cursor or change the terminal.
    """
    return escape(_CONTROL_CHARACTERS.sub("?", text))
