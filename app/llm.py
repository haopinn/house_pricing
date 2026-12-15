"""One structured-output model call for P0b classification, through pydantic-ai.

Local Qwen is reached over loopback (`qwen_model`); Luna goes through the Pi CLI (`app.p0a.PiModel`).
The model only classifies: it never sees tools, never writes SQL, and its reply is validated against a schema.
"""
from __future__ import annotations

import os

# A private loopback service makes no update calls and prints no banner.
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

import threading  # noqa: E402
from collections.abc import Callable  # noqa: E402
from typing import TypeVar  # noqa: E402

from pydantic import BaseModel  # noqa: E402
from pydantic_ai import Agent, ModelRetry, RunContext  # noqa: E402
from pydantic_ai.exceptions import (  # noqa: E402
    ModelAPIError, ModelRequestTimeout, ModelTimeoutError, UnexpectedModelBehavior,
)
from pydantic_ai.models import Model  # noqa: E402
from pydantic_ai.models.openai import OpenAIChatModel  # noqa: E402
from pydantic_ai.output import NativeOutput, PromptedOutput  # noqa: E402
from pydantic_ai.profiles import merge_profile  # noqa: E402
from pydantic_ai.profiles.openai import OpenAIModelProfile  # noqa: E402
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider  # noqa: E402
from pydantic_ai.settings import ModelSettings  # noqa: E402

ModelT = TypeVar("ModelT", bound=BaseModel)
QWEN_NAME = "qwen35"
QWEN_SETTINGS = ModelSettings(
    temperature=0.2, presence_penalty=0, seed=42, max_tokens=512, timeout=45,
    max_retries=0,  # fail fast like the old client: the SDK would otherwise retry a dead server twice
    extra_body={"chat_template_kwargs": {"enable_thinking": False}},  # the shared profile drops `thinking`
)
_local = threading.local()


class ChatFailure(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


def qwen_model() -> Model:
    """The loopback qwen35-server, one client per thread: `run_sync` keeps one event loop per thread."""
    if not hasattr(_local, "qwen"):
        provider = OpenAICompatibleProvider("llama-server", base_url="http://127.0.0.1:8035/v1")
        # llama-server reads `max_tokens`; the shared profile would send `max_completion_tokens`.
        profile = merge_profile(provider.model_profile(QWEN_NAME),
                                OpenAIModelProfile(openai_chat_supports_max_completion_tokens=False))
        _local.qwen = OpenAIChatModel(QWEN_NAME, provider=provider, profile=profile, settings=QWEN_SETTINGS)
    return _local.qwen


def classify(model: Model, system: str, message: str, schema: type[ModelT], *,
             check: Callable[[ModelT], str | None] | None = None, label: str = "模型") -> ModelT:
    """Ask `model` for one `schema` object.

    A reply that fails the schema is retried once. `check` may return feedback for one more try on the first
    attempt only; after that the caller's own guards decide. Errors become `ChatFailure` without the question
    or the reply in the message.
    """
    native = model.profile.get("supports_json_schema_output", False)
    # strict=False sends the schema as pydantic writes it. The strict transform makes every optional field required,
    # and with that grammar Qwen left chart.stat empty for "平均" (2026-12-15 parity run). Replies are still validated.
    output = (NativeOutput(schema, name=schema.__name__, strict=False, template=False) if native
              else PromptedOutput(schema, template=False))  # the prompts already carry the schema
    # No framing announcement: our prompts use no <system> tags, and Qwen's chat template rejects the extra
    # mid-conversation system message pydantic-ai would add before retry feedback (HTTP 500).
    agent = Agent(model, output_type=output, instructions=system, retries=1,
                  model_settings=ModelSettings(framing_announcement="never"))
    if check is not None:
        @agent.output_validator
        def _grounded(ctx: RunContext[None], reply: ModelT) -> ModelT:
            if ctx.retry == 0 and (feedback := check(reply)):
                raise ModelRetry(feedback)
            return reply
    try:
        result = agent.run_sync(message)
    except (ModelTimeoutError, ModelRequestTimeout):
        raise ChatFailure(504, f"{label}回應逾時。") from None
    except ModelAPIError:
        raise ChatFailure(502, f"{label}無法連線或服務錯誤。") from None
    except UnexpectedModelBehavior:
        raise ChatFailure(502, f"{label}沒有回傳有效分類。") from None
    response = result.response
    if response.model_name != model.model_name or response.finish_reason not in (None, "stop"):
        raise ChatFailure(502, f"{label}模型或結束狀態不符。")
    return result.output
