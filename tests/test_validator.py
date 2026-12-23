import sys
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, WriteFiles

from dockerpilot.agent.state import AgentState
from dockerpilot.llm.ollama import OllamaClient
from dockerpilot.schemas.agent import AgentSettings, DockerfileCandidate
from dockerpilot.schemas.project import Stack, StartCommand
from dockerpilot.tools.diagnostics import BUILD_ERRORS_TOOL
from dockerpilot.tools.registry import ToolContext, ToolRegistry
from dockerpilot.tools.validator import (
    VALIDATE_TOOL,
    check_copy_sources,
    check_no_secrets,
    check_ports,
    check_start_command,
    check_structure,
    dockerignore_excludes_env,
    parse_dockerfile,
)
from dockerpilot.utils.docker import DockerRunner

GOOD = """FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --create-home app
USER app
CMD ["python", "main.py"]
"""
PROJECT = {"requirements.txt": "flask\n", "main.py": "print('hi')\n"}
REGISTRY = ToolRegistry([VALIDATE_TOOL, BUILD_ERRORS_TOOL])


def python_stack(ports: list[int] | None = None) -> Stack:
    return Stack(
        folder=".",
        language="python",
        ports=ports or [],
        start_commands=[StartCommand(command=["python", "main.py"], key_tokens=["python", "main.py"], evidence="e")],
    )


def make_context(root: Path, docker: FakeDocker | None, content: str = GOOD, asked: list | None = None,
                 answer: bool = False, warnings: list | None = None, **settings) -> ToolContext:
    context = ToolContext(
        state=AgentState(objective="t"),
        settings=AgentSettings(project_root=root, **settings),
        llm=OllamaClient(base_url="http://unused.test"),
        docker=docker,
    )
    context.state.candidate = DockerfileCandidate(version=1, content=content, stack=". (python)")
    if asked is not None:
        context.ask = lambda question: asked.append(question) or answer
    if warnings is not None:
        context.warn = warnings.append
    return context


def checks_by_name(result) -> dict[str, dict]:
    return {check["name"]: check for check in result.data["checks"]}


# Parsing and our own checks.


def test_parse_joins_continued_lines_and_skips_comments() -> None:
    instructions = parse_dockerfile("# comment\nFROM x\nRUN apt-get update && \\\n  # inner comment\n  apt-get install -y curl\n")

    assert [(i.keyword, i.line) for i in instructions] == [("FROM", 2), ("RUN", 3)]
    assert "apt-get install -y curl" in instructions[1].arguments


def test_parse_keeps_heredoc_together() -> None:
    instructions = parse_dockerfile("FROM x\nRUN <<EOF\necho one\necho two\nEOF\nCMD [\"a\"]\n")

    assert [i.keyword for i in instructions] == ["FROM", "RUN", "CMD"]


@pytest.mark.parametrize(
    "dockerfile, problem",
    [
        ("", "empty"),
        ("RUN echo hi\nFROM x\nCMD [\"a\"]", "first instruction"),
        ("FROM x\nRUNN echo\nCMD [\"a\"]", "unknown instructions: RUNN"),
        ("FROM x\nRUN echo", "no CMD or ENTRYPOINT"),
        ('FROM x\nCMD ["python", main.py]', "not valid JSON"),
    ],
)
def test_structure_problems(dockerfile: str, problem: str) -> None:
    check = check_structure(parse_dockerfile(dockerfile))

    assert check.status == "failed"
    assert problem in check.message


def test_copy_sources_exist(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)

    assert check_copy_sources(parse_dockerfile(GOOD), root).status == "passed"


@pytest.mark.parametrize(
    "line, problem",
    [
        ("COPY app/ /app/", "does not exist"),
        ("COPY ../secrets /x", "outside the build context"),
        ("COPY .env /app/.env", "sensitive file"),
        ("COPY --from=builder /out /app", "names no earlier stage"),
        ("COPY requirements.txt", "needs a source and a destination"),
    ],
)
def test_bad_copy_sources(write_files: WriteFiles, line: str, problem: str) -> None:
    root = write_files({**PROJECT, ".env": "X=1"})

    check = check_copy_sources(parse_dockerfile(f"FROM python:3.12\n{line}\nCMD [\"x\"]"), root)

    assert check.status == "failed"
    assert problem in check.message


def test_copy_from_an_earlier_stage(write_files: WriteFiles) -> None:
    dockerfile = "FROM golang:1.22 AS build\nRUN go build -o /out/app .\nFROM gcr.io/distroless/static\nCOPY --from=build /out/app /app\nCMD [\"/app\"]"

    assert check_copy_sources(parse_dockerfile(dockerfile), write_files(PROJECT)).status == "passed"


@pytest.mark.parametrize(
    "cmd",
    ['CMD ["python", "main.py"]', 'CMD ["python3", "/app/main.py"]', "CMD python main.py",
     'ENTRYPOINT ["python"]\nCMD ["main.py"]', 'CMD ["sh", "-c", "python main.py"]'],
)
def test_start_command_with_evidence(cmd: str) -> None:
    assert check_start_command(parse_dockerfile(f"FROM x\n{cmd}"), python_stack()).status == "passed"


def test_invented_start_command_fails() -> None:
    check = check_start_command(parse_dockerfile('FROM x\nCMD ["uvicorn", "main:app"]'), python_stack())

    assert check.status == "failed"
    assert "python main.py" in check.message


def test_go_build_start_command() -> None:
    stack = Stack(folder=".", language="go", start_commands=[
        StartCommand(command=["go", "build", "-o", "/app/server", "."], key_tokens=[], kind="go_build", evidence="e")])
    good = "FROM golang:1.22 AS build\nRUN go build -o /out/server .\nFROM alpine:3.20\nCOPY --from=build /out/server /server\nCMD [\"/server\"]"
    bad = "FROM golang:1.22\nCMD [\"go\", \"run\", \".\"]"

    assert check_start_command(parse_dockerfile(good), stack).status == "passed"
    assert check_start_command(parse_dockerfile(bad), stack).status == "failed"


def test_ports_need_evidence() -> None:
    dockerfile = parse_dockerfile('FROM x\nEXPOSE 8000\nCMD ["python", "main.py", "--port", "8000"]')

    assert check_ports(dockerfile, python_stack()).status == "failed"
    assert check_ports(dockerfile, python_stack(ports=[8000])).status == "passed"


def test_hard_coded_secrets_fail() -> None:
    check = check_no_secrets(parse_dockerfile("FROM x\nENV API_KEY=abc123 DEBUG=1\nARG DB_PASSWORD=hunter2\nCMD [\"a\"]"))

    assert check.status == "failed"
    assert "API_KEY" in check.message and "DB_PASSWORD" in check.message


def test_dockerignore_env_detection(write_files: WriteFiles) -> None:
    assert dockerignore_excludes_env(write_files({".dockerignore": ".git\n.env*\n"}))


def test_dockerignore_negation_counts(write_files: WriteFiles) -> None:
    assert not dockerignore_excludes_env(write_files({".dockerignore": "**/.env\n!.env\n"}))


# The tool, Docker and builds.


def test_without_docker_the_docker_checks_are_skipped_not_passed(write_files: WriteFiles) -> None:
    result = REGISTRY.call("validate_dockerfile", {}, make_context(write_files(PROJECT), FakeDocker(available=False)))

    checks = checks_by_name(result)
    assert result.ok
    assert checks["docker_build_check"]["status"] == "skipped"
    assert checks["build"]["status"] == "skipped"
    assert "skipped" in result.summary


def test_docker_check_failure_fails_validation(write_files: WriteFiles) -> None:
    docker = FakeDocker(check_returncode=1, check_output="WARN: JSONArgsRecommended: use JSON for CMD (line 8)")

    result = REGISTRY.call("validate_dockerfile", {}, make_context(write_files(PROJECT), docker))

    assert not result.ok
    assert "JSONArgsRecommended" in checks_by_name(result)["docker_build_check"]["message"]
    check_call = next(call for call in docker.calls if call[:2] == ["build", "--check"])
    assert "empty-context" in check_call[-1]  # no project files are sent for the lint check


def test_no_build_without_approval(write_files: WriteFiles) -> None:
    docker = FakeDocker()

    result = REGISTRY.call("validate_dockerfile", {}, make_context(write_files(PROJECT), docker))

    assert result.ok
    assert docker.builds() == []
    assert checks_by_name(result)["build"]["status"] == "skipped"


def test_the_model_cannot_ask_for_a_build(write_files: WriteFiles) -> None:
    docker = FakeDocker()

    result = REGISTRY.call("validate_dockerfile", {"build": True}, make_context(write_files(PROJECT), docker))

    assert not result.ok
    assert "build" in result.error
    assert docker.builds() == []


def test_build_with_flag_uses_fixed_arguments_and_cleans_up(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)
    docker = FakeDocker()

    result = REGISTRY.call("validate_dockerfile", {}, make_context(root, docker, build=True))

    assert result.ok
    [build] = docker.builds()
    assert build[-1] == str(root.resolve())
    assert "--resource" in build and "memory=2g" in build
    dockerfile_path, content = docker.built_dockerfiles[0]
    assert not Path(dockerfile_path).resolve().is_relative_to(root.resolve())  # temp file outside the project
    assert content == GOOD
    assert not Path(dockerfile_path).exists()  # removed afterwards
    tag = build[build.index("--tag") + 1]
    assert ["image", "rm", "--force", tag] in docker.calls
    assert "run" not in [call[0] for call in docker.calls]
    assert "push" not in [word for call in docker.calls for word in call]


def test_interactive_user_is_asked_once(write_files: WriteFiles) -> None:
    asked: list[str] = []
    docker = FakeDocker()
    context = make_context(write_files(PROJECT), docker, asked=asked, answer=True, interactive=True)

    REGISTRY.call("validate_dockerfile", {}, context)
    REGISTRY.call("validate_dockerfile", {}, context)

    assert len(asked) == 1
    assert "install scripts" in asked[0]
    assert len(docker.builds()) == 2


def test_interactive_no_means_no_build(write_files: WriteFiles) -> None:
    docker = FakeDocker()
    context = make_context(write_files(PROJECT), docker, asked=[], answer=False, interactive=True)

    REGISTRY.call("validate_dockerfile", {}, context)

    assert docker.builds() == []


def test_without_resource_limits_the_build_is_skipped_unless_the_user_agrees(write_files: WriteFiles) -> None:
    warnings: list[str] = []
    docker = FakeDocker(resource_limits=False)

    result = REGISTRY.call(
        "validate_dockerfile", {}, make_context(write_files(PROJECT), docker, warnings=warnings, build=True)
    )

    assert docker.builds() == []
    assert checks_by_name(result)["build"]["status"] == "skipped"
    assert any("--resource" in warning for warning in warnings)


def test_env_files_warn_before_building(write_files: WriteFiles) -> None:
    from dockerpilot.tools.scanner import scan_project

    root = write_files({**PROJECT, ".env": "SECRET=1"})
    warnings: list[str] = []
    context = make_context(root, FakeDocker(), warnings=warnings, build=True)
    context.state.scan = scan_project(root)

    result = REGISTRY.call("validate_dockerfile", {}, context)

    assert checks_by_name(result)["env_files"]["status"] == "warning"
    assert any(".env" in warning for warning in warnings)


def test_failed_build_gives_relevant_redacted_errors(write_files: WriteFiles) -> None:
    output = "\n".join(
        ["#5 [2/4] RUN pip install -r requirements.txt"] + [f"#5 Collecting thing{n}" for n in range(50)]
        + ["#5 ERROR: Could not find a version that satisfies the requirement flask==99",
           "#5 using https://ci:topsecret@pypi.corp.example/simple",
           "ERROR: failed to solve: process did not complete successfully: exit code: 1"]
    )
    docker = FakeDocker(build_returncode=1, build_output=output)
    context = make_context(write_files(PROJECT), docker, build=True)

    validation = REGISTRY.call("validate_dockerfile", {}, context)
    errors = REGISTRY.call("get_build_errors", {}, context)

    assert not validation.ok
    assert "get_build_errors" in validation.data["next_step"]
    lines = errors.data["lines"]
    assert any("flask==99" in line for line in lines)
    assert not any("Collecting" in line for line in lines)
    assert "topsecret" not in str(lines)


def test_build_errors_without_a_failed_build(write_files: WriteFiles) -> None:
    result = REGISTRY.call("get_build_errors", {}, make_context(write_files(PROJECT), FakeDocker()))

    assert not result.ok


def test_validate_without_candidate(write_files: WriteFiles) -> None:
    context = make_context(write_files(PROJECT), FakeDocker())
    context.state.candidate = None

    result = REGISTRY.call("validate_dockerfile", {}, context)

    assert not result.ok
    assert "generate_dockerfile" in result.error


# The real runner, with Python standing in for docker.


def test_runner_never_uses_a_shell() -> None:
    result = DockerRunner(executable=sys.executable).run(["-c", "print('a; echo injected')"], timeout=30)

    assert result.returncode == 0
    assert result.output.strip() == "a; echo injected"


def test_runner_timeout_stops_child_processes() -> None:
    script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()

    result = DockerRunner(executable=sys.executable).run(["-c", script], timeout=2)

    assert result.timed_out
    # If the child survived it would hold the output pipe open for up to 10 more seconds.
    assert time.monotonic() - started < 9


def test_runner_reports_a_missing_docker() -> None:
    assert DockerRunner(executable="docker-that-does-not-exist").run(["version"], timeout=5).returncode == 127
