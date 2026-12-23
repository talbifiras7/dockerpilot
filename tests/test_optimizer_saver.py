import json
from pathlib import Path

import httpx
from conftest import FakeOllama, WriteFiles, make_symlink

from dockerpilot.agent.state import AgentState
from dockerpilot.llm.ollama import OllamaClient
from dockerpilot.schemas.agent import AgentSettings, Check, DockerfileCandidate, ValidationResult
from dockerpilot.schemas.project import Stack
from dockerpilot.tools.optimizer import OPTIMIZE_TOOL, rule_suggestions
from dockerpilot.tools.registry import ToolContext, ToolRegistry
from dockerpilot.tools.saver import SAVE_TOOL
from dockerpilot.tools.scanner import scan_project

REGISTRY = ToolRegistry([OPTIMIZE_TOOL, SAVE_TOOL])
CONTENT = 'FROM python:3.12-slim\nWORKDIR /app\nCOPY . .\nUSER app\nCMD ["python", "main.py"]\n'
PROJECT = {"requirements.txt": "flask\n", "main.py": ""}


def make_context(root: Path, fake: FakeOllama | None = None, validated: bool | None = True, answer: bool = False,
                 asked: list | None = None, **settings) -> ToolContext:
    fake = fake or FakeOllama()
    context = ToolContext(
        state=AgentState(objective="t"),
        settings=AgentSettings(project_root=root, **settings),
        llm=OllamaClient(base_url="http://ollama.test", transport=fake.transport()),
    )
    context.state.candidate = DockerfileCandidate(version=1, content=CONTENT, stack=". (python)")
    if validated is not None:
        status = "passed" if validated else "failed"
        context.state.validations.append(
            ValidationResult(candidate_version=1, checks=[Check(name="structure", status=status, message="")])
        )
    if asked is not None:
        context.ask = lambda question: asked.append(question) or answer
    return context


# Optimizer.


def titles(content: str, language: str = "python", scan=None, root: Path = Path(".")) -> list[str]:
    return [s.title for s in rule_suggestions(content, Stack(folder=".", language=language), root, scan)]


def test_rules_find_common_issues() -> None:
    found = titles("FROM python\nCOPY . .\nRUN pip install -r requirements.txt\nCMD [\"python\", \"main.py\"]")

    assert "Pin the base image python" in found
    assert "Run as a non-root user" in found
    assert "Set a working directory" in found
    assert "Install dependencies before copying all source files" in found
    assert "Use pip install --no-cache-dir" in found


def test_rules_accept_a_good_dockerfile(write_files: WriteFiles) -> None:
    root = write_files({**PROJECT, ".dockerignore": ".git\n"})
    good = ("FROM python:3.12-slim\nWORKDIR /app\nCOPY requirements.txt .\nRUN pip install --no-cache-dir -r requirements.txt\n"
            "COPY . .\nRUN useradd app\nUSER app\nCMD [\"python\", \"main.py\"]\n")

    assert titles(good, scan=scan_project(root), root=root) == []


def test_go_single_stage_and_latest_tag() -> None:
    found = titles("FROM golang:latest\nWORKDIR /src\nCOPY . .\nRUN go build -o /app .\nUSER 1000\nCMD [\"/app\"]", "go")

    assert "Pin the base image golang:latest" in found
    assert "Use a multi-stage build" in found


def test_missing_dockerignore_is_high_with_env_files(write_files: WriteFiles) -> None:
    root = write_files({**PROJECT, ".env": "A=1"})

    [suggestion] = [s for s in rule_suggestions(CONTENT, Stack(folder=".", language="python"), root, scan_project(root))
                    if s.title == "Add a .dockerignore file"]

    assert suggestion.priority == "high"


def test_rule_and_model_suggestions_are_labelled_separately(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)
    reply = {"content": json.dumps({"suggestions": [
        {"title": "Add a HEALTHCHECK", "description": "Probe the app.", "priority": "low", "reason": "Restarts."}]})}
    context = make_context(root, FakeOllama(replies=[reply]))

    result = REGISTRY.call("optimize_dockerfile", {}, context)

    assert result.ok
    assert result.data["model_recommendations"][0]["title"] == "Add a HEALTHCHECK"
    assert all(item["title"] != "Add a HEALTHCHECK" for item in result.data["rule_issues"])
    sources = {s.title: s.source for s in context.state.suggestions}
    assert sources["Add a HEALTHCHECK"] == "model"
    assert sources["Add a .dockerignore file"] == "rule"


def test_high_priority_rule_issues_are_named_in_the_next_step(write_files: WriteFiles) -> None:
    root = write_files({**PROJECT, ".dockerignore": ".git\n"})
    context = make_context(root, FakeOllama(replies=[{"content": '{"suggestions": []}'}]))
    context.state.candidate.content = CONTENT.replace("USER app\n", "")

    result = REGISTRY.call("optimize_dockerfile", {}, context)

    assert "Run as a non-root user" in result.data["next_step"]
    assert "generate_dockerfile" in result.data["next_step"]


def test_model_failure_still_gives_rule_issues(write_files: WriteFiles) -> None:
    fake = FakeOllama(replies=[httpx.Response(500, json={"error": "boom"})])

    result = REGISTRY.call("optimize_dockerfile", {}, make_context(write_files(PROJECT), fake))

    assert result.ok
    assert result.data["rule_issues"]
    assert result.data["model_recommendations"] == []
    assert "unavailable" in result.data["note"]


# Saver.


def test_saves_only_a_validated_candidate(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)

    not_validated = REGISTRY.call("save_dockerfile", {}, make_context(root, validated=None))
    failed = REGISTRY.call("save_dockerfile", {}, make_context(root, validated=False))

    assert not not_validated.ok and "validate_dockerfile" in not_validated.error
    assert not failed.ok
    assert not (root / "Dockerfile").exists()


def test_saves_to_the_output_path(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)
    context = make_context(root, output=Path("docker/Dockerfile.prod"))

    result = REGISTRY.call("save_dockerfile", {}, context)

    assert result.ok
    assert (root / "docker" / "Dockerfile.prod").read_text(encoding="utf-8") == CONTENT
    assert context.state.saved_path == "docker/Dockerfile.prod"
    assert context.state.saved_version == 1


def test_the_model_cannot_choose_the_path(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)

    result = REGISTRY.call("save_dockerfile", {"path": "../../evil"}, make_context(root))

    assert not result.ok
    assert "path" in result.error
    assert not (root / "Dockerfile").exists()


def test_output_outside_the_project_is_refused(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)

    result = REGISTRY.call("save_dockerfile", {}, make_context(root, output=Path("../Dockerfile")))

    assert result.needs_user
    assert not (root.parent / "Dockerfile").exists()


def test_existing_file_is_not_overwritten_without_permission(write_files: WriteFiles) -> None:
    root = write_files({**PROJECT, "Dockerfile": "FROM original\n"})

    result = REGISTRY.call("save_dockerfile", {}, make_context(root))

    assert result.needs_user
    assert "--force" in result.error
    assert (root / "Dockerfile").read_text() == "FROM original\n"


def test_user_can_refuse_or_allow_overwriting(write_files: WriteFiles) -> None:
    root = write_files({**PROJECT, "Dockerfile": "FROM original\n"})
    asked: list[str] = []

    refused = REGISTRY.call("save_dockerfile", {}, make_context(root, asked=asked, answer=False, interactive=True))
    assert refused.needs_user
    assert (root / "Dockerfile").read_text() == "FROM original\n"

    allowed = REGISTRY.call("save_dockerfile", {}, make_context(root, asked=asked, answer=True, interactive=True))
    assert allowed.ok
    assert (root / "Dockerfile").read_text(encoding="utf-8") == CONTENT
    assert len(asked) == 2


def test_force_overwrites(write_files: WriteFiles) -> None:
    root = write_files({**PROJECT, "Dockerfile": "FROM original\n"})

    assert REGISTRY.call("save_dockerfile", {}, make_context(root, force=True)).ok
    assert (root / "Dockerfile").read_text(encoding="utf-8") == CONTENT


def test_output_through_a_symlink_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    make_symlink(project / "linked", outside)

    result = REGISTRY.call("save_dockerfile", {}, make_context(project, output=Path("linked/Dockerfile")))

    assert not result.ok
    assert not (outside / "Dockerfile").exists()
