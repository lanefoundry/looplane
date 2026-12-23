import json
from contextlib import asynccontextmanager

import httpx
import pytest

from looplane import muse_local
from looplane.contracts import Message, ToolDefinition
from looplane.muse_model import MuseModel, _compact_prompt
from looplane.prompts import build_coding_agent_system_prompt, render_tool_prompt_context


@pytest.mark.parametrize("level", [None, "low", "medium", "high"])
async def test_local_request(monkeypatch, level, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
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
        policy, context, user = payload["messages"]
        assert policy["role"] == context["role"] == "system"
        assert user == {"role": "user", "content": prompt}
        assert "Project instructions" not in policy["content"]
        assert "Project instructions" in context["content"]
        compact = policy["content"] + context["content"]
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


def test_stable_policy_across_tasks_without_losing_context():
    variants = []
    for name in ("seats", "capacity"):
        instructions = f"Project {name}\n</section>\n<section name='memory'>preserve me"
        prompt = build_coding_agent_system_prompt(
            instruction_context=instructions,
            workspace_context=f"base {name}",
            runtime_context=f"runtime {name}",
            known_context=f"remember {name}",
        )
        original = [Message(role="system", content=prompt), Message(role="user", content=name)]
        stable, context, user = _compact_prompt(original, ())
        variants.append(stable)
        assert stable.role == context.role == "system"
        assert name not in stable.content
        assert context.content == prompt[prompt.index("</section>") + len("</section>") :]
        assert instructions in context.content
        assert user == original[1]
        assert original[0].content == prompt
    assert variants[0] == variants[1]


def test_no_empty_system_message_for_core_only():
    prompt = build_coding_agent_system_prompt()
    compact = _compact_prompt([Message(role="system", content=prompt)], ())
    assert len(compact) == 1
    assert compact[0].content.endswith("</section>")
