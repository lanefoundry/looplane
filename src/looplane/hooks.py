"""Opt-in repository-local hook commands for native agent extension points."""

from __future__ import annotations

import json
import os
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import ConfigDict, Field, field_validator

from looplane.contracts import ContractModel
from looplane.plugins import PluginError, load_project_plugins
from looplane.runtime import bounded_text, run_bounded_command, sanitized_subprocess_env

PROJECT_HOOKS_FILE = Path(".looplane") / "hooks.json"
MAX_HOOK_CONFIG_BYTES = 64 * 1024
MAX_HOOKS_PER_EVENT = 16
MAX_HOOK_ARGV_ITEMS = 32
MAX_HOOK_OUTPUT_CHARS = 8_000
MAX_HOOK_CONTEXT_CHARS = 8_000
MAX_HOOK_UPDATED_OUTPUT_CHARS = 200_000


class HookError(ValueError):
    """Raised when hook config or hook output is unsafe."""


class HookEventName(StrEnum):
    PRE_TOOL_USE = "pre_tool_use"
    POST_TOOL_USE = "post_tool_use"
    APPROVAL_REQUEST = "approval_request"
    PRE_COMPACT = "pre_compact"
    POST_COMPACT = "post_compact"


class HookDecision(ContractModel):
    """Result of a blocking hook event.

    ``additional_context`` is injected into the conversation as harness
    context (bounded, NUL-free); ``updated_output`` on ``post_tool_use``
    replaces the tool observation text the model sees. Neither can grant
    approval or bypass policy — deny remains the only blocking primitive.
    """

    decision: Literal["deny"] | None = None
    reason: str = Field(default="", max_length=2_000)
    hook: str | None = Field(default=None, max_length=512)
    additional_context: str | None = Field(default=None, max_length=MAX_HOOK_CONTEXT_CHARS)
    updated_output: str | None = Field(default=None, max_length=MAX_HOOK_UPDATED_OUTPUT_CHARS)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        value = value.strip()
        if "\x00" in value:
            raise ValueError("hook reason cannot contain NUL")
        return value

    @field_validator("additional_context", "updated_output")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if "\x00" in value:
            raise ValueError("hook context/output cannot contain NUL")
        return value or None


class HookCommandConfig(ContractModel):
    """One exact-argv hook command.

    Project hook commands are not loaded unless `LOOPLANE_ENABLE_PROJECT_HOOKS=1`.
    They receive the hook payload as JSON on stdin. Their JSON response may
    deny, inject bounded `additional_context`, and (on `post_tool_use`) replace
    the observation via `updated_output`; they cannot grant approval or bypass
    looplane policy.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    command: tuple[str, ...] = Field(min_length=1, max_length=MAX_HOOK_ARGV_ITEMS)
    timeout_seconds: float = Field(default=5.0, gt=0, le=30.0)
    tools: tuple[str, ...] = ("*",)

    @field_validator("command")
    @classmethod
    def validate_command(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            if not item or "\x00" in item:
                raise ValueError("hook command argv entries must be non-empty and NUL-free")
        return value

    @field_validator("tools")
    @classmethod
    def validate_tools(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized: list[str] = []
        for tool in value:
            tool = tool.strip()
            if not tool or "\x00" in tool:
                raise ValueError("hook tools must be non-empty and NUL-free")
            normalized.append(tool)
        return tuple(dict.fromkeys(normalized))

    def matches_tool(self, tool_name: str | None) -> bool:
        if "*" in self.tools:
            return True
        if tool_name is None:
            return False
        return tool_name in self.tools


class HookConfig(ContractModel):
    """Strict hook config loaded from `.looplane/hooks.json`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pre_tool_use: tuple[HookCommandConfig, ...] = Field(default=(), max_length=MAX_HOOKS_PER_EVENT)
    post_tool_use: tuple[HookCommandConfig, ...] = Field(default=(), max_length=MAX_HOOKS_PER_EVENT)
    approval_request: tuple[HookCommandConfig, ...] = Field(
        default=(), max_length=MAX_HOOKS_PER_EVENT
    )
    pre_compact: tuple[HookCommandConfig, ...] = Field(default=(), max_length=MAX_HOOKS_PER_EVENT)
    post_compact: tuple[HookCommandConfig, ...] = Field(default=(), max_length=MAX_HOOKS_PER_EVENT)

    def commands_for(self, event: HookEventName) -> tuple[HookCommandConfig, ...]:
        return tuple(getattr(self, event.value))


class HookRunner:
    """Run configured hook commands with bounded IO and deny-only decisions."""

    def __init__(self, config: HookConfig | None = None, *, cwd: Path | None = None) -> None:
        self.config = config or HookConfig()
        self.cwd = Path.cwd() if cwd is None else Path(cwd)

    @property
    def enabled(self) -> bool:
        return any(self.config.commands_for(event) for event in HookEventName)

    def run(self, event: HookEventName, payload: dict[str, Any]) -> HookDecision | None:
        tool_name = _payload_tool_name(payload)
        collected_context: str | None = None
        collected_output: str | None = None
        for hook in self.config.commands_for(event):
            if not hook.matches_tool(tool_name):
                continue
            decision = self._run_one(event, hook, payload)
            if decision is None:
                continue
            if collected_context is None:
                collected_context = decision.additional_context
            if collected_output is None:
                collected_output = decision.updated_output
            if decision.decision == "deny":
                if collected_context is None and collected_output is None:
                    return decision
                return decision.model_copy(
                    update={
                        "additional_context": collected_context,
                        "updated_output": collected_output,
                    }
                )
        if collected_context is not None or collected_output is not None:
            return HookDecision(
                additional_context=collected_context, updated_output=collected_output
            )
        return None

    def _run_one(
        self,
        event: HookEventName,
        hook: HookCommandConfig,
        payload: dict[str, Any],
    ) -> HookDecision | None:
        hook_payload = json.dumps(
            {"event": event.value, "payload": payload},
            ensure_ascii=False,
            sort_keys=True,
        )
        result = run_bounded_command(
            hook.command,
            cwd=self.cwd,
            timeout_seconds=hook.timeout_seconds,
            max_output_chars=MAX_HOOK_OUTPUT_CHARS,
            env=sanitized_subprocess_env(),
            stdin=hook_payload,
        )
        hook_name = " ".join(hook.command)
        if result.timed_out:
            return HookDecision(
                decision="deny",
                reason=f"hook timed out after {hook.timeout_seconds:g}s",
                hook=hook_name,
            )
        if result.returncode != 0:
            return HookDecision(
                decision="deny",
                reason=bounded_text(
                    f"hook exited {result.returncode}: {result.stderr or result.stdout}",
                    2_000,
                ),
                hook=hook_name,
            )
        output = result.stdout.strip()
        if not output:
            return None
        try:
            value = json.loads(output)
        except json.JSONDecodeError as exc:
            raise HookError(f"hook output is not valid JSON: {hook_name}") from exc
        if not isinstance(value, dict):
            raise HookError(f"hook output must be a JSON object: {hook_name}")
        decision_value = value.get("decision")
        additional_context = _hook_optional_text(
            value.get("additional_context"), hook_name, field="additional_context"
        )
        updated_output = _hook_optional_text(
            value.get("updated_output"), hook_name, field="updated_output"
        )
        if decision_value in {None, "", "allow"}:
            if additional_context is None and updated_output is None:
                return None
            return HookDecision(
                additional_context=additional_context, updated_output=updated_output
            )
        if decision_value != "deny":
            raise HookError(f"hook decision must be deny or omitted: {hook_name}")
        return HookDecision(
            decision="deny",
            reason=str(value.get("reason") or "denied by hook"),
            hook=hook_name,
            additional_context=additional_context,
            updated_output=updated_output,
        )


def load_project_hook_config(project_root: Path) -> HookConfig:
    """Load `.looplane/hooks.json`; absent config returns an empty registry."""

    value: dict[str, Any] = {}
    path = project_root / PROJECT_HOOKS_FILE
    if path.exists():
        if path.is_symlink() or not path.is_file():
            raise HookError("project hook config must be a regular file")
        with path.open("rb") as file:
            payload = file.read(MAX_HOOK_CONFIG_BYTES + 1)
        if len(payload) > MAX_HOOK_CONFIG_BYTES:
            raise HookError(f"project hook config exceeds {MAX_HOOK_CONFIG_BYTES} bytes")
        try:
            loaded = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HookError("project hook config is not valid UTF-8 JSON") from exc
        if not isinstance(loaded, dict):
            raise HookError("project hook config must be a JSON object")
        value = dict(loaded)
    try:
        for plugin in load_project_plugins(project_root):
            for event in HookEventName:
                hooks = plugin.hooks.get(event.value)
                if hooks is None:
                    continue
                if not isinstance(hooks, list):
                    raise HookError("plugin hook entries must be arrays")
                value.setdefault(event.value, [])
                if not isinstance(value[event.value], list):
                    raise HookError("project hook entries must be arrays")
                value[event.value].extend(hooks)
    except PluginError as exc:
        raise HookError(str(exc)) from exc
    try:
        return HookConfig.model_validate(value)
    except ValueError as exc:
        raise HookError(f"project hook config is invalid: {exc}") from exc


def project_hooks_enabled() -> bool:
    """Whether repo-local hook commands may execute on this host."""

    return os.environ.get("LOOPLANE_ENABLE_PROJECT_HOOKS") == "1"


def load_project_hook_runner(project_root: Path) -> HookRunner:
    """Load an enabled project hook runner, or an empty runner when disabled."""

    if not project_hooks_enabled():
        return HookRunner()
    return HookRunner(load_project_hook_config(project_root), cwd=project_root)


def _hook_optional_text(value: Any, hook_name: str, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HookError(f"hook {field} must be a string: {hook_name}")
    limit = (
        MAX_HOOK_CONTEXT_CHARS if field == "additional_context" else MAX_HOOK_UPDATED_OUTPUT_CHARS
    )
    if len(value) > limit:
        raise HookError(f"hook {field} exceeds {limit} chars: {hook_name}")
    if "\x00" in value:
        raise HookError(f"hook {field} cannot contain NUL: {hook_name}")
    return value.strip() or None


def _payload_tool_name(payload: dict[str, Any]) -> str | None:
    tool_call = payload.get("tool_call")
    if isinstance(tool_call, dict):
        name = tool_call.get("name")
        return name if isinstance(name, str) else None
    observation = payload.get("observation")
    if isinstance(observation, dict):
        name = observation.get("name")
        return name if isinstance(name, str) else None
    return None
