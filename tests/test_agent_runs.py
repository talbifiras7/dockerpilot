"""Complete agent runs: real tools, scripted model replies, fake Docker. No network."""

import json
from pathlib import Path

import pytest
from conftest import FakeDocker, FakeOllama, WriteFiles, tool_call
from typer.testing import CliRunner

import dockerpilot.cli as cli
from dockerpilot.agent.agent import run_agent
from dockerpilot.llm.ollama import OllamaClient
from dockerpilot.schemas.agent import AgentSettings

PROJECT = {
    "requirements.txt": "fastapi==0.115.0\nuvicorn==0.30.6\n",
    "main.py": "import uvicorn\nfrom fastapi import FastAPI\napp = FastAPI()\nuvicorn.run(app, host='0.0.0.0', port=8000)\n",
}
GOOD = (
    "FROM python:3.12-slim\nWORKDIR /app\nCOPY requirements.txt .\n"
    "RUN pip install --no-cache-dir -r requirements.txt\nCOPY . .\n"
    'RUN useradd --create-home app\nUSER app\nCMD ["python", "main.py"]\n'
)
# What a model tends to write without evidence: an invented server command and port.
INVENTED = 'FROM python:3.12-slim\nWORKDIR /app\nCOPY . .\nEXPOSE 8000\nCMD ["uvicorn", "main:app", "--port", "8000"]\n'


def dockerfile_reply(content: str) -> dict:
    return {"content": json.dumps({"dockerfile": content, "assumptions": ["main.py starts the server"], "uncertainties": []})}


def suggestions_reply() -> dict:
    return {"content": json.dumps({"suggestions": [
        {"title": "Add a HEALTHCHECK", "description": "Probe the app.", "priority": "low", "reason": "Faster restarts."}]})}


def happy_path() -> list:
    return [
        tool_call("scan_project", reason="See which files exist"),
        tool_call("analyze_project", reason="Find the stack"),
        tool_call("generate_dockerfile", reason="Write a first version"),
        dockerfile_reply(GOOD),
        tool_call("validate_dockerfile", reason="Check it"),
        tool_call("optimize_dockerfile", reason="Look for improvements"),
        suggestions_reply(),
        tool_call("save_dockerfile", reason="It passed"),
        {"content": "Saved a Dockerfile that runs python main.py."},
    ]


def run(root: Path, replies: list, docker: FakeDocker | None = None, online: bool = True, **settings):
    fake = FakeOllama(replies=replies, online=online)
    llm = OllamaClient(base_url="http://ollama.test", transport=fake.transport())
    report = run_agent(AgentSettings(project_root=root, **settings), llm, docker=docker or FakeDocker(available=False))
    return report, fake


def generator_prompts(fake: FakeOllama) -> list[str]:
    """The user messages of the structured-output (generator) requests, in order."""
    return [request["messages"][1]["content"] for request in fake.requests if "format" in request]


def tools_called(report) -> list[str]:
    return [record.tool for record in report.tool_calls]


def test_success(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)

    report, _ = run(root, happy_path())

    assert report.status == "succeeded", report.message
    assert report.saved_path == "Dockerfile"
    assert (root / "Dockerfile").read_text(encoding="utf-8") == GOOD
    assert tools_called(report) == [
        "scan_project", "analyze_project", "generate_dockerfile", "validate_dockerfile",
        "optimize_dockerfile", "save_dockerfile",
    ]
    assert {s.source for s in report.suggestions} == {"rule", "model"}
    checks = {c.name: c.status for c in report.validation.checks}
    assert checks["docker_build_check"] == "skipped"  # no Docker: skipped, not passed


def test_validation_failure_is_corrected(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)
    replies = [
        tool_call("generate_dockerfile"),
        dockerfile_reply(INVENTED),
        tool_call("validate_dockerfile"),
        tool_call("generate_dockerfile", feedback="Use python main.py and remove port 8000."),
        dockerfile_reply(GOOD),
        tool_call("validate_dockerfile"),
        tool_call("save_dockerfile"),
        {"content": "Done."},
    ]

    report, fake = run(root, replies)

    assert report.status == "succeeded", report.message
    assert report.candidate_version == 2
    correction_prompt = generator_prompts(fake)[1]
    assert "start_command" in correction_prompt and "ports" in correction_prompt
    assert "Use python main.py" in correction_prompt


def test_tools_in_a_different_order(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)
    replies = [
        tool_call("save_dockerfile"),  # nothing to save yet
        tool_call("validate_dockerfile"),  # nothing to validate yet
        tool_call("generate_dockerfile"),  # analyzes the project by itself
        dockerfile_reply(GOOD),
        tool_call("save_dockerfile"),  # not validated yet
        tool_call("validate_dockerfile"),
        tool_call("save_dockerfile"),
        {"content": "Done."},
    ]

    report, _ = run(root, replies)

    assert report.status == "succeeded", report.message
    assert [r.ok for r in report.tool_calls] == [False, False, True, False, True, True]


def test_repeated_action_stops(write_files: WriteFiles) -> None:
    report, _ = run(write_files(PROJECT), [tool_call("analyze_project")] * 5)

    assert report.status == "stopped"
    assert "repeated analyze_project" in report.message
    # The first call changes the state (the project gets scanned), so the second one runs too.
    assert tools_called(report) == ["analyze_project", "analyze_project"]


def test_iteration_limit(write_files: WriteFiles) -> None:
    replies = [tool_call("scan_project"), tool_call("analyze_project"), tool_call("generate_dockerfile"),
               dockerfile_reply(GOOD)] + [tool_call("validate_dockerfile")] * 5

    report, _ = run(write_files(PROJECT), replies, max_iterations=3)

    assert report.status == "stopped"
    assert "3 iterations" in report.message
    assert report.saved_path is None


def test_unknown_tool(write_files: WriteFiles) -> None:
    replies = [tool_call("run_shell", command="cat .env")] + happy_path()

    report, fake = run(write_files(PROJECT), replies)

    assert report.status == "succeeded"
    first_tool_result = next(m for m in fake.requests[1]["messages"] if m["role"] == "tool")
    assert "no tool named 'run_shell'" in first_tool_result["content"]


def test_bad_arguments(write_files: WriteFiles) -> None:
    replies = [tool_call("generate_dockerfile", feedback=["not", "text"]), tool_call("save_dockerfile", path="/etc/x")]
    replies += happy_path()

    report, _ = run(write_files(PROJECT), replies)

    assert report.status == "succeeded"
    assert report.tool_calls[0].ok is False and report.tool_calls[1].ok is False


def test_missing_start_command_stops_and_explains(write_files: WriteFiles) -> None:
    root = write_files({"package.json": '{"dependencies": {"express": "4"}}'})

    report, fake = run(root, [tool_call("analyze_project"), tool_call("generate_dockerfile")])

    assert report.status == "needs_input"
    assert "--start-command" in report.message
    assert len(fake.requests) == 2  # no Dockerfile was requested from the model


def test_ollama_offline_during_a_run(write_files: WriteFiles) -> None:
    report, _ = run(write_files(PROJECT), [], online=False)

    assert report.status == "failed"
    assert "Cannot reach Ollama" in report.message
    assert "ollama serve" in report.message


def test_build_failure_is_diagnosed_and_corrected(write_files: WriteFiles) -> None:
    root = write_files(PROJECT)
    docker = FakeDocker(build_returncode=1, build_output="ERROR: No matching distribution found for fastapi==0.115.0")
    replies = [
        tool_call("generate_dockerfile"), dockerfile_reply(GOOD),
        tool_call("validate_dockerfile"),
        tool_call("get_build_errors"),
        tool_call("generate_dockerfile", feedback="Fix the install error."), dockerfile_reply(GOOD.replace("3.12", "3.11")),
    ]

    report, fake = run(root, replies, docker=docker, build=True)

    assert report.tool_calls[1].ok is False  # the build failed
    assert report.tool_calls[2].tool == "get_build_errors" and report.tool_calls[2].ok
    assert "No matching distribution" in generator_prompts(fake)[1]


# The same runs through the command line.


@pytest.fixture
def cli_with_fakes(monkeypatch: pytest.MonkeyPatch):
    """Make `dockerpilot generate` use a FakeOllama and a FakeDocker."""
    created: dict = {}

    def install(replies: list, online: bool = True, docker: FakeDocker | None = None):
        fake = FakeOllama(replies=replies, online=online)
        created["ollama"] = fake
        created["docker"] = docker or FakeDocker(available=False)
        real_client = OllamaClient

        def make_client(**kwargs):
            return real_client(base_url="http://ollama.test", transport=fake.transport(), **kwargs)

        monkeypatch.setattr(cli, "OllamaClient", make_client)
        monkeypatch.setattr(cli, "DockerRunner", lambda: created["docker"])
        return created

    return install


def invoke(*args: str):
    return CliRunner().invoke(cli.app, ["generate", *args], env={"COLUMNS": "200"})


def test_cli_generate_success(write_files: WriteFiles, cli_with_fakes) -> None:
    root = write_files(PROJECT)
    cli_with_fakes(happy_path())

    result = invoke(str(root), "--log", str(root / "run.log"))

    assert result.exit_code == 0, result.output
    assert "SUCCEEDED" in result.output
    assert "generate_dockerfile" in result.output and "Write a first version" in result.output
    assert "Issues found by dockerpilot's rules" in result.output
    assert "Recommendations from the model" in result.output
    assert (root / "Dockerfile").exists()
    log_lines = (root / "run.log").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["tool"] for line in log_lines][0] == "scan_project"


def test_cli_generate_failure_still_prints_a_report(write_files: WriteFiles, cli_with_fakes) -> None:
    root = write_files(PROJECT)
    cli_with_fakes([tool_call("generate_dockerfile"), dockerfile_reply(INVENTED), tool_call("validate_dockerfile"),
                    {"content": "All done, the Dockerfile is perfect."}, {"content": "Yes, done."}])

    result = invoke(str(root))

    assert result.exit_code == 1
    assert "FAILED" in result.output
    assert "not saved" in result.output
    assert not (root / "Dockerfile").exists()


def test_cli_ollama_offline_is_one_line(write_files: WriteFiles, cli_with_fakes) -> None:
    cli_with_fakes([], online=False)

    result = invoke(str(write_files(PROJECT)))

    assert result.exit_code == 1
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "ollama serve" in lines[0]
    assert "Traceback" not in result.output


def test_cli_missing_model_prints_the_pull_command(write_files: WriteFiles, cli_with_fakes) -> None:
    cli_with_fakes([])

    result = invoke(str(write_files(PROJECT)), "--model", "mistral:7b")

    assert result.exit_code == 1
    assert "ollama pull mistral:7b" in result.output


def test_cli_output_outside_the_project_fails_before_any_work(write_files: WriteFiles, cli_with_fakes) -> None:
    created = cli_with_fakes(happy_path())

    result = invoke(str(write_files(PROJECT)), "--output", "../Dockerfile")

    assert result.exit_code == 1
    assert "outside the project" in result.output
    assert created["ollama"].requests == []
