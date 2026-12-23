import json
from contextlib import asynccontextmanager

import httpx
import pytest

from looplane import muse_local
from looplane.contracts import Message
from looplane.models import ProviderError
from looplane.muse_model import MuseModel, preview_sink


def chunk(delta, finish=None):
    return {
        "id": "test",
        "created": 1,
        "model": "glimmer_1_5",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


@pytest.mark.parametrize("interrupted", [False, True])
async def test_muse_stream_public_text_only(monkeypatch, interrupted, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))

    @asynccontextmanager
    async def lease():
        yield muse_local.BASE_URL

    seen = []

    async def emit(value):
        seen.append(value)

    def response(request):
        body = json.loads(request.content)
        assert body["stream"] and body["stream_options"]["include_usage"]
        frames = [
            chunk({"role": "assistant", "reasoning_content": "private"}),
            chunk({"content": "Reading "}),
            chunk({"content": "files"}),
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path":'},
                        }
                    ]
                }
            ),
        ]
        if not interrupted:
            frames.extend(
                [
                    chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"main.js"}'}}]}),
                    chunk({}, "tool_calls"),
                    {
                        **chunk({}),
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 8,
                            "total_tokens": 108,
                            "prompt_tokens_details": {"cached_tokens": 77},
                        },
                    },
                ]
            )
        data = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
        return httpx.Response(200, text=data, headers={"content-type": "text/event-stream"})

    class Client(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(response), **kwargs)

    monkeypatch.setattr(muse_local, "lease", lease)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    model = MuseModel(muse_local.MODEL_ID, None)
    token = preview_sink.set(emit)
    try:
        messages = [Message(role="user", content="read")]
        if interrupted:
            with pytest.raises(ProviderError, match="Incomplete"):
                await model.complete(messages)
        else:
            turn = await model.complete(messages)
            assert turn.content == "Reading files"
            assert turn.tool_calls[0].arguments == {"path": "main.js"}
            assert turn.tool_calls[0].tool_call_id == "call1"
            assert turn.usage.cached_input_tokens == 77
        assert seen == ["Reading ", "files"]
    finally:
        preview_sink.reset(token)
        await model.aclose()


@pytest.mark.parametrize("unexpected", [True, False])
async def test_explicit_chat_is_single_turn_and_cannot_execute_tools(
    tiny_bug_repo, tmp_path, unexpected
):
    from looplane.contracts import ModelTurn, TaskContract, ToolCall, VerificationCommand
    from looplane.loop import AgentRunner
    from looplane.models import ScriptedModel

    class Local(ScriptedModel):
        provider_name = "muse-local"

    task = TaskContract(
        repository=tiny_bug_repo,
        instruction="不用工具：說明測試",
        allowed_paths=("**",),
        verification=(VerificationCommand(name="check", argv=("true",)),),
    )
    call = ToolCall(name="shell", arguments={"command": "echo test"})
    model = Local([ModelTurn(tool_calls=(call,)) if unexpected else ModelTurn(content="ok")])
    runner = AgentRunner(task, model, tmp_path / "runs", allow_unsafe_local_exec=True)
    result = await runner.run()
    assert not model.calls[0][1]
    assert result.terminal_reason == ("unexpected_tool_call" if unexpected else "no_changes")
    assert "tool.started" not in (runner.run_dir / "events.jsonl").read_text()
    normal = AgentRunner(task.model_copy(update={"instruction": "edit"}), model, tmp_path / "runs")
    assert not normal._text_only


def test_only_successful_edits_receive_check_reminder():
    from looplane.contracts import ToolObservation
    from looplane.muse_model import _compact_prompt
    from looplane.prompts import build_coding_agent_system_prompt

    system = Message(
        role="system", content=build_coding_agent_system_prompt(workspace_context="base")
    )
    edit = ToolObservation(tool_call_id="edit", name="replace_text", ok=True, content="edited")
    messages = [system, edit]
    assert "Looplane runs declared checks" in _compact_prompt(messages, ())[-1].content
    assert messages == [system, edit]
    for other in (
        edit.model_copy(update={"ok": False, "error": "failed"}),
        edit.model_copy(update={"name": "read_file"}),
    ):
        assert _compact_prompt([system, other], ())[-1] == other
