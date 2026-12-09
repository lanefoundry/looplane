"""Delegation to the user-installed Hermes Agent (``hermes -z`` oneshot).

``hermes -z <prompt>`` is Hermes' single-shot mode: it loads tools, memory,
rules, and AGENTS.md from the current directory (approvals auto-bypassed
inside Hermes, as with other delegated external CLIs) and prints ONLY the
final response text to stdout — no banner, no event stream. Hermes owns its
authentication, provider/model configuration (``~/.hermes``), model loop, and
session state; looplane never proxies Hermes credentials.

Because oneshot stdout is the final answer rather than a JSON event stream,
the normalizer treats the whole stdout as reply text: per-line during
streaming, whole-output at completion. Failures surface through the process
exit code (missing provider configuration exits 1 with the reason on stderr).
"""

from __future__ import annotations

from looplane.backends import ExternalAgentEvent
from looplane.external_cli_base import StreamJsonCliBackend


class HermesRunner(StreamJsonCliBackend):
    backend_name = "hermes"
    local_only = True
    experimental = True

    def _argv(self, executable: str, instruction: str) -> tuple[str, ...]:
        argv = [executable, "-z", instruction]
        if self.model is not None:
            argv += ["-m", self.model]
        return tuple(argv)

    def _normalize(self, stdout: str) -> tuple[tuple[ExternalAgentEvent, ...], bool]:
        text = stdout.strip()
        if not text:
            return (), False
        return (
            (
                ExternalAgentEvent(
                    sequence=0, event_type="message", text=text, data={"source": "hermes"}
                ),
            ),
            False,
        )


# Temporary compatibility name; implementation stays here until the runtime migration.
HermesBackend = HermesRunner
