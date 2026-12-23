"""Per-turn observations for /perf. No prompts, output or tool arguments are retained."""

from collections.abc import Callable
from time import monotonic

from looplane.events import RunEvent


class TurnPerformance:
    def __init__(self, model: str, clock: Callable[[], float] = monotonic) -> None:
        self.model = model
        self.clock = clock
        self.start = clock()
        self.end: float | None = None
        self.preview: float | None = None
        self.request: float | None = None
        self.queue: float | None = None
        self.busy: float | None = None
        self.active: set[str] = set()
        self.model_time = self.queue_time = self.tool_time = 0.0
        self.calls = self.tools = self.inputs = self.outputs = self.cached = 0
        self.complete_usage = True

    def observe(self, event: RunEvent) -> None:
        if self.end is not None:
            return
        now = self.clock()
        kind, data = event.event_type, event.data
        key = data.get("tool_call_id")
        if kind == "model.requested":
            self.request = now
        elif kind == "model.queued":
            self.queue = now
        elif kind == "model.dequeued" and self.queue is not None:
            self.queue_time += now - self.queue
            self.queue = None
        elif kind == "model.delta" and self.preview is None and str(data.get("text") or "").strip():
            self.preview = now - self.start
        elif kind == "model.completed":
            self.calls += 1
            if self.request is not None:
                self.model_time += now - self.request
                self.request = None
            else:
                self.complete_usage = False
            usage = data.get("usage") or {}
            if not isinstance(usage, dict):
                self.complete_usage = False
                return
            inputs = usage.get("input_tokens", 0)
            outputs = usage.get("output_tokens", 0)
            cached = usage.get("cached_input_tokens", 0)
            if not all(isinstance(n, int) and n >= 0 for n in (inputs, outputs, cached)):
                self.complete_usage = False
                return
            if not inputs and not outputs:
                self.complete_usage = False
            self.inputs += inputs
            self.outputs += outputs
            self.cached += cached
        elif kind == "tool.started" and isinstance(key, str) and key not in self.active:
            if not self.active:
                self.busy = now
            self.active.add(key)
            self.tools += 1
        elif kind == "tool.completed" and isinstance(key, str) and key in self.active:
            self.active.remove(key)
            if not self.active and self.busy is not None:
                self.tool_time += now - self.busy
                self.busy = None

    def finish(self) -> None:
        if self.end is None:
            self.end = self.clock()

    def render(self) -> str:
        now = self.clock() if self.end is None else self.end
        state = "Running" if self.end is None else "Finished"
        lines = [f"{state} · {self.model} · {now - self.start:.2f}s elapsed"]
        if not (self.calls or self.request is not None or self.tools):
            return "\n".join([*lines, "No native model or tool timings available."])
        preview = "—" if self.preview is None else f"{self.preview:.2f}s"
        wait = self.queue_time + (now - self.queue if self.queue is not None else 0)
        busy = self.tool_time + (now - self.busy if self.busy is not None else 0)
        tool_duration = f"{busy * 1000:.2f}ms" if busy < 0.1 else f"{busy:.2f}s"
        queue = f" · Queue {wait:.2f}s" if wait or self.queue is not None else ""
        rate = "—"
        cache = "—"
        if self.complete_usage and self.model_time and self.outputs:
            rate = f"{self.outputs / self.model_time:.1f} tok/s"
        if self.complete_usage and 0 < self.cached <= self.inputs:
            percent = f"{self.cached / self.inputs:.1%}"
            if percent == "100.0%" and self.cached < self.inputs:
                percent = ">99.9%"
            elif percent == "0.0%":
                percent = "<0.1%"
            cache = f"{self.cached:,} ({percent})"
        tokens = (
            f"{self.inputs:,} in · {self.outputs:,} out" if self.inputs or self.outputs else "—"
        )
        lines.extend(
            [
                f"First preview {preview}{queue}",
                f"Model {self.calls} completed · {self.model_time:.2f}s · {rate}",
                f"Tools {self.tools} · {tool_duration} active",
                f"Reported tokens {tokens}",
                f"Cached input {cache}",
            ]
        )
        if self.request is not None and self.end is None:
            lines.append(f"Current request {now - self.request:.2f}s")
        return "\n".join(lines)
