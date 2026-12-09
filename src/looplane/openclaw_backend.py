"""Delegation to the user-installed OpenClaw agent (``openclaw agent exec``).

``openclaw agent exec`` is OpenClaw's isolated, headless embedded-agent turn:
it takes one instruction, runs in a workspace/tool cwd, and with ``--json``
prints a single stable result envelope (``ok``/``status``/``final``/``payloads``)
at exit, with process exit codes 0 (ok) / 2 (timeout) / 1 (error). OpenClaw owns
its authentication, model loop, permissions, and session state; looplane never
proxies OpenClaw credentials and never drives the Gateway daemon — the embedded
exec path is used directly.

The envelope is not an event stream, so :meth:`_normalize` extracts it from the
whole stdout instead of parsing per-line JSON events. Consequently there are no
live tool events mid-run; the reconciled events surface at completion, and the
run is still audited by looplane's disposable-clone patch boundary.
"""

from __future__ import annotations

import json
from typing import Any

from looplane.backends import ExternalAgentEvent
from looplane.external_cli_base import StreamJsonCliBackend


class OpenClawRunner(StreamJsonCliBackend):
    backend_name = "openclaw"
    local_only = True
    experimental = True

    def _argv(self, executable: str, instruction: str) -> tuple[str, ...]:
        argv = [executable, "agent", "exec", instruction, "--cwd", ".", "--json"]
        if self.model is not None:
            argv += ["--model", self.model]
        argv += ["--timeout", f"{self.timeout_seconds:g}"]
        return tuple(argv)

    @staticmethod
    def _extract_envelope(text: str) -> dict[str, Any] | None:
        """Find the agent-exec JSON envelope anywhere in stdout (tolerates banners)."""

        decoder = json.JSONDecoder()
        index = text.find("{")
        while index >= 0:
            try:
                value, _ = decoder.raw_decode(text, index)
            except json.JSONDecodeError:
                index = text.find("{", index + 1)
                continue
            if isinstance(value, dict) and "ok" in value and "status" in value:
                return value
            index = text.find("{", index + 1)
        return None

    def _normalize(self, stdout: str) -> tuple[tuple[ExternalAgentEvent, ...], bool]:
        text = stdout.strip()
        if not text:
            return (), False
        envelope = self._extract_envelope(text)
        if envelope is not None:
            events: list[ExternalAgentEvent] = []
            final = envelope.get("final")
            if isinstance(final, str) and final:
                events.append(
                    ExternalAgentEvent(
                        sequence=0, event_type="message", text=final, data={"source": "openclaw"}
                    )
                )
            error = envelope.get("error")
            error_message = error.get("message") if isinstance(error, dict) else None
            data: dict[str, Any] = {
                "source": "openclaw",
                "ok": envelope.get("ok") is True,
                "status": envelope.get("status"),
            }
            for envelope_field, data_field in (
                ("sessionId", "session_id"),
                ("model", "model"),
                ("provider", "provider"),
            ):
                value = envelope.get(envelope_field)
                if value:
                    data[data_field] = value
            if isinstance(error, dict) and error.get("kind"):
                data["error_kind"] = error["kind"]
            events.append(
                ExternalAgentEvent(
                    sequence=len(events),
                    event_type="result",
                    text=error_message if isinstance(error_message, str) else None,
                    data=data,
                )
            )
            return tuple(events), False
        if text[0] in '{["':
            # Began as JSON but no agent-exec envelope was found: malformed for the
            # final whole-stdout pass (the streaming sink ignores this flag).
            return (), True
        # Plain-text fallback (older CLIs without --json): whole output is the reply.
        return (
            (
                ExternalAgentEvent(
                    sequence=0, event_type="message", text=text, data={"source": "openclaw"}
                ),
            ),
            False,
        )

    def _status_from_events(
        self, events: tuple[ExternalAgentEvent, ...], *, returncode: int
    ) -> tuple[Any, str]:
        from looplane.backends import ExternalRunStatus

        if returncode != 0:
            return ExternalRunStatus.FAILED, "external_agent_error"
        if any(event.event_type == "result" and event.data.get("ok") is False for event in events):
            return ExternalRunStatus.FAILED, "external_agent_error"
        return ExternalRunStatus.COMPLETED, "completed"


# Temporary compatibility name; implementation stays here until the runtime migration.
OpenClawBackend = OpenClawRunner
