"""Shared test helpers."""

import json
import os
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

WriteFiles = Callable[[dict[str, str]], Path]


@pytest.fixture
def write_files(tmp_path: Path) -> WriteFiles:
    """Return a function that creates files under tmp_path from {path: text}."""

    def write(files: dict[str, str]) -> Path:
        for relative, text in files.items():
            path = tmp_path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        return tmp_path

    return write


def make_symlink(link: Path, target: Path) -> None:
    """Create a symlink, or skip the test where the system refuses (often Windows)."""
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"cannot create symlinks here: {error}")


class FakeOllama:
    """A fake Ollama server for httpx.MockTransport.

    replies are the /api/chat answers, in order: each one is either a message
    dict ({"content": ..., "tool_calls": [...]}) or an httpx.Response.
    requests keeps the JSON body of every /api/chat request.
    """

    def __init__(
        self,
        replies: list | None = None,
        models: dict[str, list[str]] | None = None,
        online: bool = True,
    ) -> None:
        self.replies = list(replies or [])
        self.models = {"qwen3:8b": ["completion", "tools", "thinking"]} if models is None else models
        self.online = online
        self.requests: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if not self.online:
            raise httpx.ConnectError("connection refused", request=request)
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.0"})
        if request.url.path == "/api/show":
            name = json.loads(request.content)["model"]
            if name not in self.models:
                return httpx.Response(404, json={"error": f"model '{name}' not found"})
            return httpx.Response(200, json={"capabilities": self.models[name]})
        if request.url.path == "/api/chat":
            body = json.loads(request.content)
            self.requests.append(body)
            if not self.replies:
                return httpx.Response(200, json=_chat_body(body["model"], {"content": "I am done."}))
            reply = self.replies.pop(0)
            if isinstance(reply, httpx.Response):
                return reply
            return httpx.Response(200, json=_chat_body(body["model"], reply))
        return httpx.Response(404, json={"error": "not found"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def _chat_body(model: str, message: dict) -> dict:
    return {
        "model": model,
        "message": {"role": "assistant", "content": "", **message},
        "done": True,
        "done_reason": "stop",
    }


def tool_call(name: str, **arguments) -> dict:
    """Return a scripted assistant message that calls one tool natively."""
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": arguments}}]}


class FakeDocker:
    """A stand-in for DockerRunner that records every docker command."""

    def __init__(
        self,
        available: bool = True,
        check_returncode: int = 0,
        check_output: str = "",
        build_returncode: int = 0,
        build_output: str = "#1 DONE",
        resource_limits: bool = True,
    ) -> None:
        self.available = available
        self.check_returncode = check_returncode
        self.check_output = check_output
        self.build_returncode = build_returncode
        self.build_output = build_output
        self.resource_limits = resource_limits
        self.calls: list[list[str]] = []
        self.built_dockerfiles: list[tuple[str, str]] = []  # (path, content) at build time

    def run(self, args: list[str], timeout: float):
        from dockerpilot.utils.docker import CommandResult

        assert isinstance(args, list) and all(isinstance(a, str) for a in args)
        self.calls.append(list(args))
        if args[0] == "version":
            return CommandResult(0 if self.available else 1, "27.3.1" if self.available else "cannot connect")
        if args[:2] == ["build", "--check"]:
            return CommandResult(self.check_returncode, self.check_output)
        if args[:3] == ["buildx", "build", "--help"]:
            return CommandResult(0, "--resource stringArray  Resource limits" if self.resource_limits else "--tag")
        if args[:2] == ["buildx", "build"]:
            path = args[args.index("--file") + 1]
            self.built_dockerfiles.append((path, Path(path).read_text(encoding="utf-8")))
            return CommandResult(self.build_returncode, self.build_output)
        if args[:2] == ["image", "rm"]:
            return CommandResult(0, "")
        raise AssertionError(f"unexpected docker command: {args}")

    def builds(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["buildx", "build"] and "--help" not in call]
