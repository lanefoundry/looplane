import json
from unittest.mock import Mock

import httpx
import pytest

from looplane import qwen4_local as local
from looplane.contracts import Message, ToolDefinition
from looplane.models import ProviderError
from looplane.qwen4_model import Qwen4Model


def test_shards_and_server_flags(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(local.shutil, "which", lambda _: "/bin/llama-server")
    path = local.model_path()
    path.parent.mkdir(parents=True)
    path.touch()
    assert not local.installed()
    other = path.with_name(path.name.replace("00001", "00002"))
    other.touch()
    assert local.installed()
    launch = Mock()
    monkeypatch.setattr(local.subprocess, "Popen", launch)
    local._launch()
    args = launch.call_args.args[0]
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("--model") + 1] == str(path)
    assert args[args.index("--device") + 1] == "MTL0"
    assert "OPENAI_API_KEY" not in launch.call_args.kwargs["env"]
    monkeypatch.setenv("LOOPLANE_QWEN4_MODEL", str(other))
    assert not local.installed()
    monkeypatch.setenv("LOOPLANE_QWEN4_MODEL", "repo.gguf")
    assert not local.installed()


def transport(monkeypatch, respond):
    factory = httpx.AsyncClient

    class client(factory):
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False
            super().__init__(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)


@pytest.mark.parametrize("level", [None, "off", "low", "high", "xhigh"])
async def test_chat_tools(monkeypatch, level):
    def respond(request):
        assert request.url.host == "127.0.0.1" and request.url.port == 11442
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": local.MODEL_ID}]})
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer local-only"
        data = json.loads(request.content)
        assert data["chat_template_kwargs"] == {
            "enable_thinking": level not in (None, "off"),
            "reasoning_effort": level or "off",
        }
        assert data["tools"][0]["function"]["name"] == "read_file"
        call = {
            "id": "call1",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
        }
        return httpx.Response(
            200,
            json={
                "id": "test",
                "object": "chat.completion",
                "created": 1,
                "model": local.MODEL_ID,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [call],
                            "reasoning_content": "internal",
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 21,
                    "total_tokens": 141,
                    "prompt_tokens_details": {"cached_tokens": 42},
                },
            },
        )

    transport(monkeypatch, respond)
    model = Qwen4Model(local.MODEL_ID)
    if level:
        model.set_effort(level)
    try:
        tool = ToolDefinition(
            name="read_file",
            description="Read",
            input_schema={"type": "object", "properties": {}},
            read_only=True,
        )
        turn = await model.complete([Message(role="user", content="read a.py")], [tool])
        assert turn.tool_calls[0].arguments == {"path": "a.py"}
        assert not turn.content
        assert turn.usage.cached_input_tokens == 42
    finally:
        await model.aclose()


async def test_wrong_service_gets_no_prompt(monkeypatch):
    def respond(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"data": [{"id": "other"}]})

    transport(monkeypatch, respond)
    model = Qwen4Model(local.MODEL_ID)
    try:
        with pytest.raises(ProviderError, match="11442"):
            await model.complete([Message(role="user", content="private")])
    finally:
        await model.aclose()
