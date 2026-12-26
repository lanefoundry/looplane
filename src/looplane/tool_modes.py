"""Lightweight mode defaults shared by the TUI and native runner."""

import os

MODES = ("fast", "balanced", "full")


def resolve_mode(provider: str | None, override: str | None = None) -> str:
    requested = override or os.getenv("LOOPLANE_TOOL_MODE", "")
    if requested.strip().lower() in MODES:
        return requested.strip().lower()
    legacy = os.getenv("LOOPLANE_TOOL_SEARCH")
    if legacy is not None:
        return "fast" if legacy == "1" else "full"
    return "balanced" if provider in {"muse-local", "qwen4-local"} else "full"
