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
