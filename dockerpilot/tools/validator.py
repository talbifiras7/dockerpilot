"""The validate_dockerfile tool: our own checks, docker build --check, and an optional build.

Our checks always run: valid structure, COPY sources that exist, start
commands and ports backed by evidence, and no secrets. docker build --check
runs when Docker is available; otherwise it is reported as skipped, never as
passed. A real build runs only when the user approved it, with --build or by
answering a prompt. The model cannot approve it.
"""

import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from dockerpilot.agent.state import AgentState
from dockerpilot.schemas.agent import AgentSettings, BuildResult, Check, ToolResult, ValidationResult
from dockerpilot.schemas.project import Stack
from dockerpilot.tools.analyzer import ensure_analysis, target_stack
from dockerpilot.tools.diagnostics import relevant_error_lines
from dockerpilot.tools.manifests import find_ports
from dockerpilot.tools.registry import Tool, ToolArgs, ToolContext, ToolError
from dockerpilot.utils.docker import DockerRunner
from dockerpilot.utils.filesystem import FileAccessError, read_project_file
from dockerpilot.utils.security import is_sensitive_file, redact_secrets

KNOWN_INSTRUCTIONS = frozenset(
    {
        "FROM", "RUN", "CMD", "LABEL", "MAINTAINER", "EXPOSE", "ENV", "ADD", "COPY", "ENTRYPOINT",
        "VOLUME", "USER", "WORKDIR", "ARG", "ONBUILD", "STOPSIGNAL", "HEALTHCHECK", "SHELL",
    }
)  # fmt: skip

CHECK_TIMEOUT = 120.0  # seconds for docker build --check
BUILD_MEMORY = "memory=2g"
BUILD_CPU = "cpu-quota=200000"  # two CPUs (the period is 100000)
MAX_BUILD_OUTPUT = 8_000

BUILD_QUESTION = (
    "Run a real docker build of this Dockerfile? A build runs the project's own install scripts "
    "(for example pip or npm install) with network access. The image is removed afterwards."
)
NO_LIMITS_QUESTION = (
    "This Docker version cannot limit the build's memory and CPU (docker buildx build --resource). "
    "Build without limits?"
)


# Reading a Dockerfile.


@dataclass
class Instruction:
    keyword: str
    arguments: str
    line: int


_HEREDOC = re.compile(r"<<-?[\"']?([A-Za-z_][A-Za-z0-9_]*)[\"']?")


def parse_dockerfile(text: str) -> list[Instruction]:
    """Split a Dockerfile into instructions, joining continued lines and heredocs."""
    instructions: list[Instruction] = []
    lines = text.splitlines()
    buffer = ""
    start = 0
    index = 0
    while index < len(lines):
        number = index + 1
        line = lines[index].rstrip()
        index += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue  # comments may also sit inside a continued instruction
        if not buffer:
            start = number
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        buffer += line
        parts = buffer.strip().split(None, 1)
        keyword, arguments = parts[0].upper(), parts[1] if len(parts) > 1 else ""
        heredoc = _HEREDOC.search(arguments) if keyword in ("RUN", "COPY", "ADD") else None
        if heredoc:
            end = heredoc.group(1)
            while index < len(lines) and lines[index].strip() != end:
                arguments += "\n" + lines[index]
                index += 1
            index += 1  # skip the end marker
        instructions.append(Instruction(keyword, arguments.strip(), start))
        buffer = ""
    if buffer:
        parts = buffer.strip().split(None, 1)
        instructions.append(Instruction(parts[0].upper(), parts[1] if len(parts) > 1 else "", start))
    return instructions


def command_words(arguments: str) -> list[str]:
    """Words of a CMD, ENTRYPOINT, RUN or COPY, in exec form (JSON) or shell form."""
    text = arguments.strip()
    if text.startswith("["):
        try:
            value = json.loads(text)
        except ValueError:
            return text.split()
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return value
        return text.split()
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def split_flags(words: list[str]) -> tuple[dict[str, str], list[str]]:
    """Separate --flag=value options of COPY or ADD from the paths."""
    flags: dict[str, str] = {}
    rest = []
    for word in words:
        if word.startswith("--") and not rest:
            name, _, value = word[2:].partition("=")
            flags[name] = value
        else:
            rest.append(word)
    return flags, rest


@dataclass
class Stage:
    index: int
    name: str | None
    image: str
    instructions: list[Instruction]


def stages_of(instructions: list[Instruction]) -> list[Stage]:
    stages: list[Stage] = []
    for instruction in instructions:
        if instruction.keyword == "FROM":
            words = [w for w in instruction.arguments.split() if not w.startswith("--")]
            image = words[0] if words else ""
            name = words[2].lower() if len(words) >= 3 and words[1].lower() == "as" else None
            stages.append(Stage(len(stages), name, image, []))
        elif stages:
            stages[-1].instructions.append(instruction)
    return stages


def final_command(stage: Stage) -> list[str]:
    """The words the container runs: ENTRYPOINT followed by CMD, as Docker combines them."""
    entrypoint: list[str] = []
    cmd: list[str] = []
    for instruction in stage.instructions:
        if instruction.keyword == "ENTRYPOINT":
            entrypoint = command_words(instruction.arguments)
        elif instruction.keyword == "CMD":
            cmd = command_words(instruction.arguments)
    return entrypoint + cmd


# Our own checks. Each returns one Check.


def check_structure(instructions: list[Instruction]) -> Check:
    problems = []
    if not instructions:
        return Check(name="structure", status="failed", message="The Dockerfile is empty.")
    unknown = sorted({i.keyword for i in instructions if i.keyword not in KNOWN_INSTRUCTIONS})
    if unknown:
        problems.append("unknown instructions: " + ", ".join(unknown))
    first = next((i for i in instructions if i.keyword != "ARG"), None)
    if first is None or first.keyword != "FROM":
        problems.append("the first instruction (after ARG) must be FROM")
    for instruction in instructions:
        if instruction.keyword == "FROM" and not instruction.arguments.split():
            problems.append(f"line {instruction.line}: FROM has no image")
        if instruction.keyword in ("CMD", "ENTRYPOINT", "RUN") and instruction.arguments.startswith("["):
            try:
                json.loads(instruction.arguments)
            except ValueError:
                problems.append(f"line {instruction.line}: {instruction.keyword} is not valid JSON exec form")
    stages = stages_of(instructions)
    if stages and not final_command(stages[-1]):
        problems.append("the final stage has no CMD or ENTRYPOINT")
    if problems:
        return Check(name="structure", status="failed", message="; ".join(problems) + ".")
    return Check(name="structure", status="passed", message=f"{len(stages)} stage(s), {len(instructions)} instructions.")


def _source_exists(root: Path, source: str) -> bool:
    if any(character in source for character in "*?["):
        try:
            return any(True for _ in root.glob(source))
        except (ValueError, OSError):
            return False
    return os.path.lexists(root / source)


def check_copy_sources(instructions: list[Instruction], root: Path) -> Check:
    problems = []
    notes = []
    for stage in stages_of(instructions):
        for instruction in stage.instructions:
            if instruction.keyword not in ("COPY", "ADD"):
                continue
            if "<<" in instruction.arguments:
                continue  # a heredoc writes its own content
            flags, words = split_flags(command_words(instruction.arguments))
            where = f"line {instruction.line}: {instruction.keyword}"
            if len(words) < 2:
                problems.append(f"{where} needs a source and a destination")
                continue
            if "from" in flags:
                origin = flags["from"].lower()
                earlier = {s.name for s in stages_of(instructions)[: stage.index] if s.name}
                if origin.isdigit():
                    if int(origin) >= stage.index:
                        problems.append(f"{where} --from={origin} is not an earlier stage")
                elif origin not in earlier and not any(c in origin for c in ":/."):
                    problems.append(f"{where} --from={origin} names no earlier stage")
                continue
            for source in words[:-1]:
                if instruction.keyword == "ADD" and source.startswith(("http://", "https://")):
                    notes.append(f"{where} downloads {source}; it was not checked")
                    continue
                if "$" in source:
                    notes.append(f"{where} {source} uses a variable; it was not checked")
                    continue
                normalized = posixpath.normpath(source.lstrip("/")) if source.strip("/") else "."
                if ".." in PurePosixPath(normalized).parts:
                    problems.append(f"{where} {source} points outside the build context")
                elif is_sensitive_file(PurePosixPath(normalized).name):
                    problems.append(f"{where} {source} copies a sensitive file into the image")
                elif normalized != "." and not _source_exists(root, normalized):
                    problems.append(f"{where} {source} does not exist in the project")
    if problems:
        return Check(name="copy_sources", status="failed", message="; ".join(problems) + ".")
    message = "Every COPY and ADD source exists in the project or an earlier stage."
    if notes:
        return Check(name="copy_sources", status="warning", message=message + " Not checked: " + "; ".join(notes) + ".")
    return Check(name="copy_sources", status="passed", message=message)


def _normalize_word(word: str) -> str:
    """'/usr/local/bin/python3.12' -> 'python'; 'src/server.js' -> 'server.js'."""
    name = posixpath.basename(word) or word
    return re.sub(r"^python3(\.\d+)?$", "python", name)


def check_start_command(instructions: list[Instruction], stack: Stack) -> Check:
    stages = stages_of(instructions)
    if not stages:
        return Check(name="start_command", status="failed", message="There is no stage to start.")
    command = final_command(stages[-1])
    if len(command) >= 3 and command[0] in ("/bin/sh", "sh", "/bin/bash", "bash") and command[1] == "-c":
        command = command_words(command[2])  # look inside sh -c "..."
    words = {_normalize_word(word) for word in command}
    for start in stack.start_commands:
        if start.kind == "go_build":
            go_builds = [i for i in instructions if i.keyword == "RUN" and "go build" in i.arguments]
            outputs = set()
            for run in go_builds:
                run_words = command_words(run.arguments)
                outputs |= {_normalize_word(run_words[k + 1]) for k, w in enumerate(run_words[:-1]) if w == "-o"}
            if go_builds and command and (not outputs or words & outputs):
                return Check(name="start_command", status="passed", message=f"Runs the Go program ({start.evidence}).")
        elif start.key_tokens and all(_normalize_word(token) in words for token in start.key_tokens):
            return Check(name="start_command", status="passed", message=f"Uses {' '.join(start.command)} ({start.evidence}).")
    allowed = "; ".join(" ".join(c.command) for c in stack.start_commands) or "none"
    return Check(
        name="start_command",
        status="failed",
        message=f"The start command {' '.join(command) or '(none)'} is not backed by evidence. Use one of: {allowed}.",
    )


def check_ports(instructions: list[Instruction], stack: Stack) -> Check:
    used: list[int] = []
    for instruction in instructions:
        if instruction.keyword == "EXPOSE":
            for value in instruction.arguments.split():
                number = value.split("/", 1)[0]
                if number.isdigit():
                    used.append(int(number))
        elif instruction.keyword in ("CMD", "ENTRYPOINT", "ENV"):
            used += find_ports(" ".join(command_words(instruction.arguments)))
    without_evidence = sorted({port for port in used if port not in stack.ports})
    if without_evidence:
        known = ", ".join(str(port) for port in stack.ports) or "none"
        return Check(
            name="ports",
            status="failed",
            message=f"Port(s) {', '.join(map(str, without_evidence))} have no evidence (ports with evidence: {known}). "
            "Remove them, or the user can pass --port.",
        )
    if not used:
        return Check(name="ports", status="passed", message="No port is used.")
    return Check(name="ports", status="passed", message="Every port used has evidence.")


_SECRET_NAME = re.compile(r"(?i)(password|passwd|secret|token|api[_\-]?key|access[_\-]?key|private[_\-]?key)")


def check_no_secrets(instructions: list[Instruction]) -> Check:
    problems = []
    for instruction in instructions:
        if instruction.keyword not in ("ENV", "ARG"):
            continue
        for word in command_words(instruction.arguments):
            name, separator, value = word.partition("=")
            if separator and value and _SECRET_NAME.search(name):
                problems.append(f"line {instruction.line}: {instruction.keyword} {name} has a hard-coded value")
        if instruction.keyword == "ENV" and "=" not in instruction.arguments:
            words = instruction.arguments.split(None, 1)
            if len(words) == 2 and _SECRET_NAME.search(words[0]):
                problems.append(f"line {instruction.line}: ENV {words[0]} has a hard-coded value")
    if problems:
        return Check(name="no_secrets", status="failed", message="; ".join(problems) + ". Pass secrets at run time.")
    return Check(name="no_secrets", status="passed", message="No hard-coded secrets found.")


def dockerignore_excludes_env(root: Path) -> bool:
    """True if the project's .dockerignore keeps .env files out of the build context."""
    try:
        text = read_project_file(root, ".dockerignore")
    except FileAccessError:
        return False
    excluded = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = line.lstrip("!").lstrip("/")
        pattern = pattern[3:] if pattern.startswith("**/") else pattern
        if fnmatchcase(".env", pattern):
            excluded = not negated
    return excluded


def copies_whole_context(instruction: Instruction) -> bool:
    """True for COPY . . and similar: the whole project goes into the image."""
    if instruction.keyword not in ("COPY", "ADD"):
        return False
    flags, words = split_flags(command_words(instruction.arguments))
    if "from" in flags:
        return False
    return any(source.strip("/") in ("", ".") for source in words[:-1])


def check_env_files(instructions: list[Instruction], state: AgentState, root: Path) -> Check:
    copies_everything = any(copies_whole_context(instruction) for instruction in instructions)
    env_files = state.scan.env_file_count if state.scan else 0
    if env_files and copies_everything and not dockerignore_excludes_env(root):
        return Check(
            name="env_files",
            status="warning",
            message=f"The project has {env_files} .env file(s) and the Dockerfile copies the whole folder, "
            "but .dockerignore does not exclude .env. They would end up in the image.",
        )
    return Check(name="env_files", status="passed", message="No .env file reaches the image.")


# Docker: the lint check and the optional real build.


def docker_available(runner: DockerRunner | None) -> bool:
    if runner is None:
        return False
    result = runner.run(["version", "--format", "{{.Server.Version}}"], timeout=20)
    return result.returncode == 0


def run_docker_check(runner: DockerRunner, content: str) -> Check:
    """docker build --check with an empty context, so no project file is sent."""
    workdir = Path(tempfile.mkdtemp(prefix="dockerpilot-check-"))
    try:
        dockerfile = workdir / "Dockerfile"
        dockerfile.write_text(content, encoding="utf-8")
        context = workdir / "empty-context"
        context.mkdir()
        result = runner.run(["build", "--check", "--file", str(dockerfile), str(context)], timeout=CHECK_TIMEOUT)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if result.timed_out:
        return Check(name="docker_build_check", status="skipped", message=f"Timed out after {CHECK_TIMEOUT:.0f} s.")
    if result.returncode == 0:
        return Check(name="docker_build_check", status="passed", message="docker build --check found no problems.")
    lines = relevant_error_lines(result.output, limit=10)
    return Check(name="docker_build_check", status="failed", message="\n".join(lines) or "docker build --check failed.")


def supports_resource_limits(runner: DockerRunner) -> bool:
    help_text = runner.run(["buildx", "build", "--help"], timeout=30).output
    return "--resource" in help_text


def build_is_approved(context: ToolContext) -> bool:
    """Ask once per run. Only the user's --build or answer counts, never the model."""
    state = context.state
    if state.build_approved is None:
        if context.settings.build:
            state.build_approved = True
        elif context.settings.interactive:
            state.build_approved = context.ask(BUILD_QUESTION)
        else:
            state.build_approved = False
    return state.build_approved


def run_build(runner: DockerRunner, content: str, settings: AgentSettings, version: int, limits: bool) -> BuildResult:
    """Build in a temporary folder outside the project; remove the image afterwards."""
    workdir = Path(tempfile.mkdtemp(prefix="dockerpilot-build-"))
    tag = f"dockerpilot-check:{secrets.token_hex(6)}"
    try:
        dockerfile = workdir / "Dockerfile"
        dockerfile.write_text(content, encoding="utf-8")
        args = ["buildx", "build", "--file", str(dockerfile), "--tag", tag, "--progress", "plain", "--load"]
        if limits:
            args += ["--resource", BUILD_MEMORY, "--resource", BUILD_CPU]
        args.append(str(settings.project_root.resolve()))
        result = runner.run(args, timeout=settings.build_timeout)
    finally:
        runner.run(["image", "rm", "--force", tag], timeout=60)
        shutil.rmtree(workdir, ignore_errors=True)
    output = redact_secrets(result.output[-MAX_BUILD_OUTPUT:])
    if result.timed_out:
        return BuildResult(candidate_version=version, status="timed_out", returncode=None, output=output)
    status = "passed" if result.returncode == 0 else "failed"
    return BuildResult(candidate_version=version, status=status, returncode=result.returncode, output=output)


def _build_check(context: ToolContext, content: str, version: int) -> Check:
    """Decide whether to build, and build. Returns the build check."""
    if not build_is_approved(context):
        return Check(name="build", status="skipped", message="Not approved by the user (pass --build to run one).")
    runner = context.docker
    limits = supports_resource_limits(runner)
    if not limits:
        context.warn("docker buildx build --resource is not supported: the build cannot be limited.")
        if not (context.settings.interactive and context.ask(NO_LIMITS_QUESTION)):
            return Check(name="build", status="skipped", message="Resource limits are not supported; not built.")
    state = context.state
    if state.scan and state.scan.env_file_count and not dockerignore_excludes_env(context.settings.project_root):
        context.warn(
            "The project has .env files and .dockerignore does not exclude them: "
            "the build context sent to Docker includes them."
        )
    build = run_build(runner, content, context.settings, version, limits)
    state.builds.append(build)
    if build.status == "passed":
        return Check(name="build", status="passed", message="docker build succeeded; the image was removed.")
    return Check(name="build", status="failed", message=f"docker build {build.status}. Call get_build_errors.")


# The tool.


class ValidateArgs(ToolArgs):
    """validate_dockerfile takes no arguments besides the reason."""


def validate_candidate(context: ToolContext) -> ValidationResult:
    state = context.state
    if state.candidate is None:
        raise ToolError("There is no Dockerfile yet. Call generate_dockerfile first.")
    root = context.settings.project_root
    stack = target_stack(ensure_analysis(context), context.settings)
    instructions = parse_dockerfile(state.candidate.content)
    checks = [
        check_structure(instructions),
        check_copy_sources(instructions, root),
        check_start_command(instructions, stack),
        check_ports(instructions, stack),
        check_no_secrets(instructions),
        check_env_files(instructions, state, root),
    ]
    if docker_available(context.docker):
        checks.append(run_docker_check(context.docker, state.candidate.content))
        if all(check.status != "failed" for check in checks):
            checks.append(_build_check(context, state.candidate.content, state.candidate.version))
    else:
        checks.append(
            Check(name="docker_build_check", status="skipped", message="Docker is not available, so it did not run.")
        )
        checks.append(Check(name="build", status="skipped", message="Docker is not available."))
    return ValidationResult(candidate_version=state.candidate.version, checks=checks)


def run_validate_tool(args: ValidateArgs, context: ToolContext) -> ToolResult:
    validation = validate_candidate(context)
    context.state.validations.append(validation)
    failed = validation.failed_checks()
    version = validation.candidate_version
    if not failed:
        skipped = [c.name for c in validation.checks if c.status == "skipped"]
        summary = f"Version {version} passed validation" + (f" ({', '.join(skipped)} skipped)" if skipped else "")
        next_step = "Call optimize_dockerfile for suggestions, then save_dockerfile."
    else:
        summary = f"Version {version} failed: " + ", ".join(check.name for check in failed)
        if any(check.name == "build" for check in failed):
            next_step = "Call get_build_errors, then generate_dockerfile with feedback."
        else:
            next_step = "Call generate_dockerfile with feedback that names each failed check."
    return ToolResult(
        ok=not failed,
        summary=summary,
        data={
            "version": version,
            "passed": not failed,
            "checks": [check.model_dump() for check in validation.checks],
            "next_step": next_step,
        },
    )


VALIDATE_TOOL = Tool(
    name="validate_dockerfile",
    description=(
        "Check the current Dockerfile: structure, COPY sources, evidence for the start command and "
        "ports, secrets, and docker build --check when Docker is available. Runs a real build only if "
        "the user approved it."
    ),
    args_model=ValidateArgs,
    run=run_validate_tool,
)
