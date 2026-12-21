"""Local-only Muse adapter for the native Looplane agent."""

from collections.abc import Sequence

import httpx
from openai import AsyncOpenAI

from looplane import muse_local
from looplane.contracts import ConversationItem, ModelTurn, ToolDefinition
from looplane.models import OpenAICompatibleModel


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

    async def complete(
        self, messages: Sequence[ConversationItem], tools: Sequence[ToolDefinition] = ()
    ) -> ModelTurn:
        await muse_local.ensure_started()
        return await super().complete(messages, tools)
