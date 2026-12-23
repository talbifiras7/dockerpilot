"""Everything the agent knows during one run."""

import time
from typing import Any

from pydantic import BaseModel, Field

from dockerpilot.schemas.agent import (
    AgentStatus,
    BuildResult,
    DockerfileCandidate,
    Suggestion,
    ToolCallRecord,
    ValidationResult,
)
from dockerpilot.schemas.project import ProjectAnalysis, ProjectScan


class AgentState(BaseModel):
    """The agent's memory. Tools update it; the final report is read from it."""

    objective: str
    scan: ProjectScan | None = None
    analysis: ProjectAnalysis | None = None
    messages: list[dict[str, Any]] = Field(default_factory=list)
    tool_history: list[ToolCallRecord] = Field(default_factory=list)
    candidate: DockerfileCandidate | None = None
    validations: list[ValidationResult] = Field(default_factory=list)
    builds: list[BuildResult] = Field(default_factory=list)
    build_approved: bool | None = None  # None: the user has not been asked yet
    suggestions: list[Suggestion] = Field(default_factory=list)
    saved_path: str | None = None
    saved_version: int | None = None
    iteration: int = 0
    status: AgentStatus = "running"
    stop_reason: str = ""
    started_at: float = Field(default_factory=time.monotonic)

    def current_validation(self) -> ValidationResult | None:
        """Return the latest validation of the current candidate, if any."""
        if self.candidate is None:
            return None
        for validation in reversed(self.validations):
            if validation.candidate_version == self.candidate.version:
                return validation
        return None

    def current_build(self) -> BuildResult | None:
        """Return the latest build of the current candidate, if any."""
        if self.candidate is None:
            return None
        for build in reversed(self.builds):
            if build.candidate_version == self.candidate.version:
                return build
        return None

    def candidate_is_valid(self) -> bool:
        """True when the current candidate passed validation (and its build, if one ran)."""
        validation = self.current_validation()
        build = self.current_build()
        return validation is not None and validation.passed and (build is None or build.status == "passed")

    def is_success(self) -> bool:
        """True only when the current candidate passed validation and was saved."""
        return (
            self.candidate is not None
            and self.saved_version == self.candidate.version
            and self.candidate_is_valid()
        )

    def fingerprint(self) -> str:
        """A short text that changes whenever the agent learns something new.

        The loop uses it to tell a useful repeated call from a stuck one.
        """
        validation = self.current_validation()
        build = self.current_build()
        return "|".join(
            str(part)
            for part in (
                self.scan is not None,
                self.analysis is not None,
                self.candidate.version if self.candidate else 0,
                validation.passed if validation else None,
                build.status if build else None,
                len(self.suggestions),
                self.saved_version,
            )
        )
