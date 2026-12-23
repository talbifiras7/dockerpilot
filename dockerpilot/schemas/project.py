"""Data models for what the scanner and the analyzer find in a project."""

from typing import Literal

from pydantic import BaseModel, Field


class ScannedFile(BaseModel):
    """A relevant file found by the scanner. Only its name and size are known."""

    path: str = Field(..., description="Path relative to the project root, with forward slashes.")
    size: int = Field(..., description="Size of the file in bytes.")


class ProjectScan(BaseModel):
    """The result of walking a project folder without opening any file."""

    files: list[ScannedFile] = Field(..., description="Relevant files, in the order they were found.")
    sensitive_count: int = 0
    env_file_count: int = 0
    skipped_dir_count: int = 0
    symlink_count: int = 0
    oversized_count: int = 0
    files_seen: int = 0
    truncated: bool = False
    truncation_reasons: list[str] = Field(default_factory=list)

    def paths(self) -> set[str]:
        """Return the set of relevant file paths."""
        return {file.path for file in self.files}


Language = Literal["python", "node", "java", "go"]


class Evidence(BaseModel):
    """One observation that supports a conclusion, and the file it came from."""

    file: str
    detail: str


class EntryPoint(BaseModel):
    """A file that might be where the program starts."""

    path: str
    evidence: str


class StartCommand(BaseModel):
    """A way to start the program that is backed by evidence.

    key_tokens are the words a Dockerfile's CMD or ENTRYPOINT must contain to
    count as using this command. kind "go_build" means: the Dockerfile builds
    the Go program and runs the result.
    """

    command: list[str]
    key_tokens: list[str]
    evidence: str
    kind: Literal["exec", "go_build"] = "exec"


class Stack(BaseModel):
    """One language found in one folder of the project."""

    folder: str = Field(..., description="Folder relative to the project root; '.' is the root.")
    language: Language
    package_manager: str = "unknown"
    package_manager_evidence: list[Evidence] = Field(default_factory=list)
    entry_points: list[EntryPoint] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    # Facts read from allowlisted manifests. Empty until the manifests are read.
    language_version: str | None = None
    language_version_evidence: str | None = None
    framework: str | None = None
    framework_evidence: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    scripts: dict[str, str] = Field(default_factory=dict)
    ports: list[int] = Field(default_factory=list)
    port_evidence: list[str] = Field(default_factory=list)
    start_commands: list[StartCommand] = Field(default_factory=list)
    build_output: str | None = None

    @property
    def label(self) -> str:
        """A short name such as 'api (python)'."""
        return f"{self.folder} ({self.language})"


class ProjectAnalysis(BaseModel):
    """Every stack found in a project, without picking a main one."""

    stacks: list[Stack] = Field(default_factory=list)
    docker_files: list[str] = Field(default_factory=list)
    readme_files: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
