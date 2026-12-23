import httpx
import pytest
from conftest import FakeOllama, tool_call

from dockerpilot.llm.ollama import (
    DEFAULT_URL,
    OllamaClient,
    OllamaError,
    looks_like_text_tool_call,
    ollama_url_from_env,
)


def client_for(fake: FakeOllama, model: str = "qwen3:8b") -> OllamaClient:
    return OllamaClient(model=model, base_url="http://ollama.test", transport=fake.transport())


def test_ready_when_model_supports_tools() -> None:
    client = client_for(FakeOllama())

    client.check_ready()

    assert "tools" in client.capabilities


def test_offline_suggests_starting_ollama() -> None:
    with pytest.raises(OllamaError) as caught:
        client_for(FakeOllama(online=False)).check_ready()

    assert "Cannot reach Ollama" in str(caught.value)
    assert caught.value.fix and "ollama serve" in caught.value.fix


def test_missing_model_suggests_pull() -> None:
    with pytest.raises(OllamaError) as caught:
        client_for(FakeOllama(), model="llama3:8b").check_ready()

    assert caught.value.fix == "ollama pull llama3:8b"


def test_model_without_tools_suggests_another_model() -> None:
    fake = FakeOllama(models={"tiny:1b": ["completion"]})

    with pytest.raises(OllamaError) as caught:
        client_for(fake, model="tiny:1b").check_ready()

    assert "does not support tool calling" in str(caught.value)
    assert "qwen3:8b" in caught.value.fix


def test_chat_sends_tools_without_streaming_and_parses_calls() -> None:
    fake = FakeOllama(replies=[tool_call("scan_project", reason="start")])
    client = client_for(fake)
    client.check_ready()
    tools = [{"type": "function", "function": {"name": "scan_project", "parameters": {"type": "object"}}}]

    message = client.chat([{"role": "user", "content": "hi"}], tools=tools)

    body = fake.requests[0]
    assert body["stream"] is False
    assert body["tools"] == tools
    assert body["think"] is False
    assert body["options"]["num_ctx"] > 2048
    assert message.tool_calls[0].function.name == "scan_project"
    assert message.tool_calls[0].function.arguments == {"reason": "start"}


def test_think_is_not_sent_to_models_that_cannot_think() -> None:
    fake = FakeOllama(models={"plain:7b": ["completion", "tools"]}, replies=[{"content": "ok"}])
    client = client_for(fake, model="plain:7b")
    client.check_ready()

    client.chat([{"role": "user", "content": "hi"}])

    assert "think" not in fake.requests[0]


def test_gpu_layers_are_sent_as_num_gpu() -> None:
    fake = FakeOllama(replies=[{"content": "ok"}])
    client = OllamaClient(base_url="http://ollama.test", gpu_layers=16, transport=fake.transport())

    client.chat([{"role": "user", "content": "hi"}])

    assert fake.requests[0]["options"]["num_gpu"] == 16


def test_reply_in_wrong_shape_is_an_error() -> None:
    fake = FakeOllama(replies=[httpx.Response(200, json={"model": "qwen3:8b", "message": {"tool_calls": "oops"}})])

    with pytest.raises(OllamaError) as caught:
        client_for(fake).chat([{"role": "user", "content": "hi"}])

    assert "unexpected shape" in str(caught.value)


def test_arguments_must_be_an_object() -> None:
    bad = {"tool_calls": [{"function": {"name": "scan_project", "arguments": "not an object"}}]}

    with pytest.raises(OllamaError):
        client_for(FakeOllama(replies=[bad])).chat([{"role": "user", "content": "hi"}])


def test_out_of_memory_suggests_fewer_gpu_layers() -> None:
    fake = FakeOllama(replies=[httpx.Response(500, json={"error": "CUDA error: out of memory"})])

    with pytest.raises(OllamaError) as caught:
        client_for(fake).chat([{"role": "user", "content": "hi"}])

    assert "--gpu-layers" in caught.value.fix


def test_timeout_is_an_error_with_a_fix() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    client = OllamaClient(base_url="http://ollama.test", transport=httpx.MockTransport(slow))

    with pytest.raises(OllamaError) as caught:
        client.chat([{"role": "user", "content": "hi"}])

    assert "--llm-timeout" in caught.value.fix


def test_url_comes_from_environment() -> None:
    assert ollama_url_from_env({}) == DEFAULT_URL
    assert ollama_url_from_env({"DOCKERPILOT_OLLAMA_URL": "gpu-box:11434/"}) == "http://gpu-box:11434"


@pytest.mark.parametrize(
    "content",
    [
        '{"name": "scan_project", "arguments": {}}',
        '```json\n{"name": "scan_project", "arguments": {}}\n```',
        '<tool_call>{"name": "scan_project"}</tool_call>',
        'I will call it now: {"function": {"name": "scan_project", "arguments": {}}}',
    ],
)
def test_text_tool_calls_are_detected(content: str) -> None:
    assert looks_like_text_tool_call(content, {"scan_project"})


@pytest.mark.parametrize("content", ["", "The Dockerfile is saved.", '{"name": "something_else"}'])
def test_ordinary_text_is_not_a_tool_call(content: str) -> None:
    assert not looks_like_text_tool_call(content, {"scan_project"})
