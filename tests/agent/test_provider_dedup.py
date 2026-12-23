from unittest.mock import AsyncMock, Mock

from looplane.agent.context import runtime_context_providers
from looplane.contracts import InjectedContext, Message
from looplane.conversation_runtime import RuntimeInjectedContext


async def collect(history, *values):
    blocking = AsyncMock(
        return_value=tuple(
            RuntimeInjectedContext(source=name, content=text) for name, text in values
        )
    )
    update = await runtime_context_providers(
        Mock(task_id="fixture"),
        Mock(enabled=True),
        blocking,
        messages=history,
        run_id="test",
        sequence=2,
        step=1,
    )
    blocking.assert_awaited_once()
    return update


async def test_static_context_keeps_dynamic_sources_and_event_counts():
    initial = await collect([], ("repo", "same"), ("step", "1"))
    history = [*initial.additions, Message(role="assistant", content="ok")]
    update = await collect(history, ("repo", "same"), ("step", "2"))
    assert [m.content for m in update.additions] == ["2"]
    assert update.events[0].data == {"sources": ["step"], "items": 1}
    history.extend(update.additions)
    same = await collect(history, ("repo", "same"), ("step", "2"))
    assert not same.events and not same.additions
    reverted = await collect(history, ("step", "1"))
    assert reverted.additions == (initial.additions[1],)


async def test_context_reappears_after_summary_or_new_user_message():
    first = await collect([], ("repo", "same"))
    for history in (
        [InjectedContext(source="history_summary_fallback", content="summary")],
        [*first.additions, Message(role="user", content="continue")],
    ):
        assert await collect(history, ("repo", "same")) == first


async def test_ambiguous_or_truncated_sources_are_preserved():
    items = (("repo", "first"), ("repo", "second"), ("界" * 50, "third"))
    initial = await collect([], *items)
    assert await collect(initial.additions, *items) == initial
    assert (await collect(initial.additions, ("repo", "second"))).additions
