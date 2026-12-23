"""A small client for Ollama's chat API, with native tool calling.

Requests go to POST /api/chat with "stream": false. Tools are sent as JSON
schemas; the reply carries message.tool_calls[].function with a name and an
arguments object. Every reply is checked with Pydantic before it is used.
"""

import json
import os
import re
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from dockerpilot.errors import DockerPilotError

DEFAULT_MODEL = "qwen3:8b"
DEFAULT_URL = "http://localhost:11434"
URL_ENV_VAR = "DOCKERPILOT_OLLAMA_URL"
DEFAULT_READ_TIMEOUT = 600.0  # seconds; local models on a laptop can be slow
DEFAULT_CONTEXT_SIZE = 8192  # tokens; Ollama's default is too small for the tool schemas


class OllamaError(DockerPilotError):
    """Ollama could not be used. fix says how to solve it, when we know."""


class FunctionCall(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolCall(BaseModel):
    function: FunctionCall


class AssistantMessage(BaseModel):
    role: str = "assistant"
    content: str = ""
    thinking: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)

    @field_validator("content", mode="before")
    @classmethod
    def _none_is_empty_text(cls, value: Any) -> Any:
        return "" if value is None else value

    @field_validator("tool_calls", mode="before")
    @classmethod
    def _none_is_empty_list(cls, value: Any) -> Any:
        return [] if value is None else value


class ChatResponse(BaseModel):
    model: str
    message: AssistantMessage
    done: bool = True
    done_reason: str | None = None


class ShowResponse(BaseModel):
    capabilities: list[str] | None = None


def ollama_url_from_env(environ: dict[str, str] | None = None) -> str:
    """Return Ollama's address from DOCKERPILOT_OLLAMA_URL, or the default."""
    environ = os.environ if environ is None else environ
    url = environ.get(URL_ENV_VAR, "").strip() or DEFAULT_URL
    if "://" not in url:
        url = "http://" + url
    return url.rstrip("/")


class OllamaClient:
    """Talks to one Ollama model. Use check_ready() before the first chat()."""

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        base_url: str | None = None,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        context_size: int = DEFAULT_CONTEXT_SIZE,
        gpu_layers: int | None = None,
        think: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url or ollama_url_from_env()
        self.read_timeout = read_timeout
        self.context_size = context_size
        self.gpu_layers = gpu_layers
        self.think = think
        self.capabilities: list[str] = []
        timeout = httpx.Timeout(connect=10.0, read=read_timeout, write=30.0, pool=10.0)
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "OllamaClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        try:
            return self._http.request(method, path, json=body)
        except httpx.ConnectError as error:
            raise OllamaError(
                f"Cannot reach Ollama at {self.base_url}.",
                fix=f"Start Ollama with: ollama serve (or set {URL_ENV_VAR} to its address)",
            ) from error
        except httpx.TimeoutException as error:
            raise OllamaError(
                f"Ollama did not answer within {self.read_timeout:.0f} seconds.",
                fix="Raise the limit with --llm-timeout, or use a smaller model with --model",
            ) from error
        except httpx.HTTPError as error:
            raise OllamaError(f"The request to Ollama failed: {error}") from error

    def _json(self, response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as error:
            raise OllamaError("Ollama sent a reply that is not JSON.") from error
        if not isinstance(data, dict):
            raise OllamaError("Ollama sent a reply that is not a JSON object.")
        return data

    def _raise_for_error(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        try:
            message = str(response.json().get("error", response.text))
        except ValueError:
            message = response.text
        message = message.strip().splitlines()[0] if message.strip() else f"HTTP {response.status_code}"
        if "out of memory" in message.lower():
            raise OllamaError(
                f"Ollama ran out of memory loading {self.model}: {message}",
                fix="Put fewer layers on the GPU with --gpu-layers 16 (or lower), or use a smaller model",
            )
        raise OllamaError(f"Ollama returned HTTP {response.status_code}: {message}")

    def check_ready(self) -> None:
        """Check that Ollama runs and the model is installed and supports tools.

        Raises OllamaError with the exact command that fixes the problem.
        """
        self._raise_for_error(self._request("GET", "/api/version"))

        response = self._request("POST", "/api/show", {"model": self.model})
        if response.status_code == 404:
            raise OllamaError(f"The model {self.model} is not installed.", fix=f"ollama pull {self.model}")
        self._raise_for_error(response)
        try:
            show = ShowResponse.model_validate(self._json(response))
        except ValidationError as error:
            raise OllamaError("Ollama described the model in an unexpected shape.") from error

        if show.capabilities is None:
            raise OllamaError(
                "Ollama did not say whether the model supports tool calling; it may be too old.",
                fix="Update Ollama from https://ollama.com/download",
            )
        if "tools" not in show.capabilities:
            raise OllamaError(
                f"The model {self.model} does not support tool calling.",
                fix=f"Use a model that does: ollama pull {DEFAULT_MODEL}, then --model {DEFAULT_MODEL}",
            )
        self.capabilities = show.capabilities

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> AssistantMessage:
        """Send one chat request and return the validated assistant message.

        response_format is a JSON schema the reply's content must follow.
        """
        options: dict[str, Any] = {"num_ctx": self.context_size}
        if self.gpu_layers is not None:
            options["num_gpu"] = self.gpu_layers
        body: dict[str, Any] = {"model": self.model, "messages": messages, "stream": False, "options": options}
        if tools:
            body["tools"] = tools
        if response_format is not None:
            body["format"] = response_format
        # Only send "think" to models that can think; others may reject it.
        if "thinking" in self.capabilities:
            body["think"] = self.think

        response = self._request("POST", "/api/chat", body)
        self._raise_for_error(response)
        try:
            return ChatResponse.model_validate(self._json(response)).message
        except ValidationError as error:
            first = error.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise OllamaError(f"Ollama sent a reply in an unexpected shape ({where}: {first['msg']}).") from error


_CODE_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
_TEXT_TOOL_MARKERS = ("<tool_call>", "<function=", "<|tool_call", "[TOOL_CALLS]")


def _parse_json_object(text: str) -> Any:
    """Return the JSON value in text, or in its first {...} part, or None."""
    for candidate in (text, text[text.find("{") : text.rfind("}") + 1]):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return None


def looks_like_text_tool_call(content: str, tool_names: set[str]) -> bool:
    """Return True if the model wrote a tool call as plain text instead of natively."""
    text = _CODE_FENCE.sub("", content.strip())
    if not text:
        return False
    if any(marker in text for marker in _TEXT_TOOL_MARKERS):
        return True
    value = _parse_json_object(text)
    calls = value if isinstance(value, list) else [value]
    for call in calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        name = call.get("name") or (function.get("name") if isinstance(function, dict) else function)
        if name in tool_names:
            return True
    return False
