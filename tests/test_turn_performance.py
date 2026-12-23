import asyncio

from looplane.cli_config import CliConfig
from looplane.contracts import RunResult, RunStatus
from looplane.events import RunEvent
from looplane.terminal.performance import TurnPerformance
from looplane.tui import MessageComposer, TimelineEntry, looplaneApp


def event(kind, **data):
    return RunEvent(run_id="run", sequence=0, event_type=kind, data=data)


def test_overlapping_tools_queue_and_weighted_usage():
    now = 0
    perf = TurnPerformance("test", lambda: now)
    perf.observe(event("model.requested"))
    perf.observe(event("model.queued"))
    now = 1
    assert "Queue 1.00s" in perf.render()
    perf.observe(event("model.dequeued"))
    perf.observe(event("model.delta", text="  "))
    now = 2
    perf.observe(event("model.delta", text="private"))
    perf.observe(
        event(
            "model.completed",
            usage=dict(input_tokens=100, output_tokens=10, cached_input_tokens=50),
        )
    )
    perf.observe(event("tool.started", tool_call_id="a"))
    now = 3
    perf.observe(event("tool.started", tool_call_id="b"))
    now = 4
    perf.observe(event("tool.completed", tool_call_id="a"))
    now = 5
    perf.observe(event("tool.completed", tool_call_id="b"))
    perf.observe(event("tool.completed", tool_call_id="denied"))
    perf.observe(event("model.requested"))
    now = 8
    perf.observe(
        event(
            "model.completed",
            usage=dict(input_tokens=300, output_tokens=40, cached_input_tokens=250),
        )
    )
    perf.finish()
    now = 100
    view = perf.render()
    for text in (
        "8.00s elapsed",
        "First preview 2.00s",
        "Queue 1.00s",
        "5.00s · 10.0 tok/s",
        "Tools 2 · 3.00s",
        "400 in · 50 out",
        "300 (75.0%)",
    ):
        assert text in view
    assert "private" not in view


def test_no_stream_or_usage_does_not_invent_metrics():
    perf = TurnPerformance("test")
    assert "No native" in perf.render()
    perf.observe(event("model.requested"))
    perf.observe(event("model.completed", content="answer"))
    assert "First preview —" in perf.render()
    assert "Cached input —" in perf.render()
    assert "tok/s" not in perf.render()


async def test_perf_command_live_and_finished(tmp_path):
    ready = asyncio.Event()
    release = asyncio.Event()

    def factory(request, policy, sink):
        class Runner:
            async def run(self):
                await sink.emit(event("model.requested", step=1))
                ready.set()
                await release.wait()
                await sink.emit(
                    event(
                        "model.completed",
                        step=1,
                        content="ok",
                        tool_calls=[],
                        usage={"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 4},
                    )
                )
                return RunResult(
                    run_id="run",
                    task_id="task",
                    status=RunStatus.COMPLETED,
                    summary="ok",
                    terminal_reason="no_changes",
                )

        return Runner(), None

    app = looplaneApp(
        repository=tmp_path,
        config=CliConfig(runtime="looplane-agent", provider="ollama", model="qwen3:4b"),
        runner_factory=factory,
        providers=(),
    )
    async with app.run_test(size=(90, 32)) as pilot:

        async def submit(text):
            app.query_one("#task", MessageComposer).load_text(text)
            await pilot.press("enter")
            await pilot.pause()

        def latest():
            entry = [e for e in app.query(TimelineEntry) if e.title == "Performance"][-1]
            return entry.query_one(".timeline-detail").render().plain

        await submit("/perf")
        assert "No turn" in latest()
        await submit("hello")
        try:
            await asyncio.wait_for(ready.wait(), 3)
            await submit("/perf")
            assert "Current request" in latest()
        finally:
            release.set()
        await pilot.pause()
        await submit("/perf")
        assert "Finished" in latest() and "80.0%" in latest()


def test_near_full_cache_does_not_display_full_hit():
    perf = TurnPerformance("test")
    perf.observe(event("model.requested"))
    perf.observe(
        event("model.completed", usage={"input_tokens": 3146, "cached_input_tokens": 3145})
    )
    assert "Cached input 3,145 (>99.9%)" in perf.render()
