"""Local-only Muse adapter for the native Looplane agent."""

from collections.abc import Sequence

import httpx
from openai import AsyncOpenAI

from looplane import muse_local
from looplane.contracts import ConversationItem, Message, ModelTurn, ToolDefinition
from looplane.models import OpenAICompatibleModel
from looplane.prompts import CODING_AGENT_SYSTEM_PROMPT, render_tool_prompt_context


def _compact_prompt(
    messages: Sequence[ConversationItem], tools: Sequence[ToolDefinition]
) -> Sequence[ConversationItem]:
    """Reduce only the native stable prefix. Never rewrite project or conversation data."""
    if not messages or not isinstance(first := messages[0], Message) or first.role != "system":
        return messages
    text = first.content or ""
    core = CODING_AGENT_SYSTEM_PROMPT.strip()
    header = "<section name='core_policy' cache='stable'>\n"
    if not text.startswith(header + core + "\n</section>"):
        return messages
    # Keep all policy rules. The examples repeat tool instructions except for direct replies.
    rules, _, rest = core.partition("\nExamples:\n")
    _, separator, style = rest.partition("\nResponse style:")
    if separator:
        core = (
            rules
            + "\nAnswer conversational questions directly without tools.\n"
            + separator
            + style
        )
    suffix = text[len(header + CODING_AGENT_SYSTEM_PROMPT.strip()) :]
    # The schema already supplies each description. Keep planning flags and any planner policy.
    marker = "\n</section>\n\n<section name='tool_policy' cache='stable'>\n"
    index = render_tool_prompt_context(tools)
    if index and suffix.startswith(marker + index):
        flags = render_tool_prompt_context(
            [t.model_copy(update={"description": ""}) for t in tools]
        )
        suffix = marker + flags + suffix[len(marker + index) :]
    return [first.model_copy(update={"content": header + core + suffix}), *messages[1:]]


class MuseModel(OpenAICompatibleModel):
    def __init__(self, model: str, base_url: str | None) -> None:
        if model != muse_local.MODEL_ID or base_url not in (None, muse_local.BASE_URL):
            raise ValueError("Muse Local supports only glimmer_1_5 on the local Metal server")
        client = AsyncOpenAI(
            api_key="local-only",
            organization="",
            project="",
            base_url=muse_local.BASE_URL,
            max_retries=0,
            http_client=httpx.AsyncClient(trust_env=False, timeout=600),
        )
        super().__init__(
            model=model,
            provider_name="muse-local",
            supports_tool_calling=True,
            base_url=muse_local.BASE_URL,
            client=client,
            extra_body={"reasoning_effort": "low"},
            max_tokens=4096,
        )
        self._owns_client = True

    def set_effort(self, level: str | None) -> None:
        self._extra_body["reasoning_effort"] = level if level in ("medium", "high") else "low"

    async def complete(
        self, messages: Sequence[ConversationItem], tools: Sequence[ToolDefinition] = ()
    ) -> ModelTurn:
        async with muse_local.lease():
            return await super().complete(_compact_prompt(messages, tools), tools)
