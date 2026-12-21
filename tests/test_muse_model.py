import json
from contextlib import asynccontextmanager

import httpx
import pytest

from looplane import muse_local
from looplane.contracts import Message, ToolDefinition
from looplane.muse_model import MuseModel, _compact_prompt
from looplane.prompts import build_coding_agent_system_prompt, render_tool_prompt_context


@pytest.mark.parametrize("level", [None, "low", "medium", "high"])
async def test_local_request(monkeypatch, level):
    tool = ToolDefinition(
        name="read_file",
        read_only=True,
        description="Read a local file",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    )
    index = render_tool_prompt_context([tool])
    prompt = build_coding_agent_system_prompt(
        tool_context=index + "\n\nplanner policy",
        instruction_context="Project instructions\nExamples:\nDo not delete",
    )
    messages = [Message(role="system", content=prompt), Message(role="user", content=prompt)]
    active = False

    @asynccontextmanager
    async def lease():
        nonlocal active
        active = True
        try:
            yield muse_local.BASE_URL
        finally:
            active = False

    def respond(request):
        assert active
        assert str(request.url) == muse_local.BASE_URL + "/chat/completions"
        payload = json.loads(request.content)
        assert payload["reasoning_effort"] == (level or "low")
        assert payload["messages"][1]["content"] == prompt
        compact = payload["messages"][0]["content"]
        assert len(compact) < len(prompt)
        assert "Project instructions\nExamples:\nDo not delete" in compact
        assert "planner policy" in compact
        assert "Never read or expose credentials" in compact
        assert "publish_changes" in compact
        assert "read_file (read_only)" in compact
        assert tool.description not in compact
        function = payload["tools"][0]["function"]
        assert function["description"] == tool.description
        assert function["parameters"] == tool.input_schema
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                        "index": 0,
                    }
                ]
            },
        )

    monkeypatch.setattr(muse_local, "lease", lease)

    class LocalClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False
            super().__init__(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", LocalClient)
    model = MuseModel(muse_local.MODEL_ID, None)
    try:
        if level:
            model.set_effort(level)
        assert (await model.complete(messages, [tool])).content == "ok"
        assert not active
        assert messages[0].content == prompt
    finally:
        await model.aclose()


def test_non_native_system_prompt_unchanged():
    messages = [Message(role="system", content="custom instructions\nExamples:\nkeep")]
    assert _compact_prompt(messages, ()) is messages
