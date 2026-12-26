"""Supported reasoning levels for Looplane's fixed local model profiles."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@runtime_checkable
class EffortControl(Protocol):
    def set_effort(self, level: str | None) -> None: ...


@dataclass(frozen=True)
class ThinkingProfile:
    levels: tuple[str, ...]
    default: str
    fast: str | None = None


_PROFILES = {
    "muse-local": ThinkingProfile(("low", "medium", "high"), "low", fast="low"),
    "qwen4-local": ThinkingProfile(("off", "low", "high", "xhigh"), "off"),
}


def levels(provider: str | None) -> tuple[str, ...]:
    profile = _PROFILES.get(provider or "")
    return profile.levels if profile else ()


def default_level(provider: str | None) -> str:
    profile = _PROFILES.get(provider or "")
    return profile.default if profile else "auto"


def fast_level(provider: str | None) -> str | None:
    profile = _PROFILES.get(provider or "")
    return profile.fast if profile else None


def effective_level(provider: str | None, requested: str | None, tool_mode: str) -> str:
    profile = _PROFILES.get(provider or "")
    if profile is None:
        return requested or "auto"
    if tool_mode == "fast" and profile.fast:
        return profile.fast
    return requested if requested in profile.levels else profile.default
