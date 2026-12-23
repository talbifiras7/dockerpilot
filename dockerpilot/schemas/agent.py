"""Data models for the agent: tool results, its findings and the final report."""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

AgentStatus = Literal["running", "succeeded", "failed", "needs_input", "stopped"]
CheckStatus = Literal["passed", "failed", "skipped", "warning"]
Priority = Literal["high", "medium", "low"]


class ToolResult(BaseModel):
    """What a tool returns. It goes back to the model as JSON.

    needs_user means the agent cannot go on without the user, for example
    because evidence is missing. The loop stops when it sees it.
    """

    ok: bool
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    needs_user: bool = False

    def for_model(self) -> str:
        """Return the compact JSON text sent to the model as the tool result."""
        body: dict[str, Any] = {"ok": self.ok, "summary": self.summary}
        if self.error:
            body["error"] = self.error
        if self.data:
            body["data"] = self.data
        return json.dumps(body, ensure_ascii=False)


class ToolCallRecord(BaseModel):
    """One line of the tool-call log. Arguments are already cleaned of secrets."""

    iteration: int
    tool: str
    arguments: dict[str, Any]
    ok: bool
    summary: str
    seconds: float


class DockerfileCandidate(BaseModel):
    """A Dockerfile the generator wrote. version goes up by one each time."""

    version: int
    content: str
    stack: str
    assumptions: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)


class Check(BaseModel):
    """One validation check. "skipped" never counts as passed."""

    name: str
    status: CheckStatus
    message: str


class ValidationResult(BaseModel):
    candidate_version: int
    checks: list[Check]

    @property
    def passed(self) -> bool:
        return all(check.status != "failed" for check in self.checks)

    def failed_checks(self) -> list[Check]:
        return [check for check in self.checks if check.status == "failed"]


class BuildResult(BaseModel):
    """The outcome of a real docker build. output is shortened and redacted."""

    candidate_version: int
    status: Literal["passed", "failed", "timed_out"]
    returncode: int | None
    output: str


class Suggestion(BaseModel):
    """An improvement idea. source says whether our rules or the model found it."""

    title: str
    description: str
    priority: Priority
    reason: str
    source: Literal["rule", "model"]


class AgentSettings(BaseModel):
    """Choices made by the user on the command line. The model cannot change them."""

    project_root: Path
    output: Path = Path("Dockerfile")
    force: bool = False
    build: bool = False
    build_timeout: float = 600.0
    interactive: bool = False
    max_iterations: int = 15
    max_seconds: float = 15 * 60
    stack: str | None = None
    start_command: str | None = None
    ports: list[int] = Field(default_factory=list)
    log_file: Path | None = None


class FinalReport(BaseModel):
    """The end result, built from the agent's state and never from the model's claims."""

    status: AgentStatus
    message: str
    iterations: int
    elapsed_seconds: float
    saved_path: str | None = None
    dockerfile: str | None = None
    candidate_version: int | None = None
    validation: ValidationResult | None = None
    build: BuildResult | None = None
    assumptions: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    suggestions: list[Suggestion] = Field(default_factory=list)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
