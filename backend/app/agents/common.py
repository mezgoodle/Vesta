"""Common utilities, model resolution, and configuration builders for ADK agents."""

from collections.abc import AsyncGenerator
import logging
import os
from typing import TYPE_CHECKING, Any
import warnings

from google.adk.models import BaseLlm, FallbackModel
from google.adk.models.google_llm import Gemini
from google.adk.models.lite_llm import LiteLlm, LiteLLMClient
from google.genai.types import (
    GenerateContentConfig,
    HttpOptions,
    ThinkingConfig,
    ThinkingLevel,
)

if TYPE_CHECKING:
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse

logger = logging.getLogger(__name__)

DEFAULT_CEREBRAS_MODELS: tuple[str, ...] = (
    "cerebras/gpt-oss-120b",
    "cerebras/qwen-3.8-27b",
)
DEFAULT_GROQ_MODELS: tuple[str, ...] = (
    "groq/openai/gpt-oss-120b",
    "groq/llama-3.3-70b-versatile",
)
DEFAULT_GEMINI_FALLBACK_MODEL = "gemini-3.5-flash"

_PROVIDER_ENV_KEYS: tuple[str, ...] = (
    "GOOGLE_API_KEY",
    "CEREBRAS_API_KEY",
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
)


def _clean_setting_str(val: object) -> str:
    """Return a stripped string value, ignoring non-strings such as MagicMock."""
    return val.strip() if isinstance(val, str) else ""


def is_gemini_model_name(model_name: str) -> bool:
    """Return True if ``model_name`` refers to a native Google Gemini/Gemma-4 model."""
    cleaned = model_name.strip()
    if not cleaned:
        return False
    lower = cleaned.lower()
    if cleaned.startswith("projects/") and "/models/gemini" in lower:
        return True
    if "/" in cleaned:
        return False
    return lower.startswith(("gemini-", "gemma-4"))


def _map_budget_to_gemini_3_level(
    model_lower: str,
    thinking_budget: int,
) -> ThinkingLevel | None:
    """Map an integer thinking budget to a supported Gemini 3 ThinkingLevel."""
    if thinking_budget < 0:
        return None
    if thinking_budget == 0:
        if "flash" in model_lower:
            return ThinkingLevel.MINIMAL
        return ThinkingLevel.LOW
    if thinking_budget <= 2048:
        return ThinkingLevel.LOW
    if thinking_budget <= 8192:
        return ThinkingLevel.MEDIUM if "flash" in model_lower else ThinkingLevel.LOW
    return ThinkingLevel.HIGH


def build_thinking_config(
    model: str,
    thinking_budget: int | None = None,
) -> ThinkingConfig | None:
    """
    Build the appropriate ThinkingConfig based on the model family.

    Non-Gemini models (e.g. LiteLLM ``cerebras/*``, ``groq/*``) return ``None``
    so their native reasoning configuration is left untouched.
    For Gemini 3 models (e.g. gemini-3.5-flash-lite, gemini-3.7-flash),
    thinking_budget is mapped to a model-supported ThinkingLevel because
    integer thinking_budget is not recommended.
    For Gemini 2.5 Pro, thinking_budget=0 is omitted because thinking cannot be disabled.
    For other Gemini 2.x models, thinking_budget is passed directly.
    """
    if thinking_budget is None or not is_gemini_model_name(model):
        return None

    model_lower = model.lower()
    if "gemini-3" in model_lower:
        level = _map_budget_to_gemini_3_level(model_lower, thinking_budget)
        return ThinkingConfig(thinking_level=level) if level is not None else None
    if "gemini-2.5-pro" in model_lower and thinking_budget == 0:
        return None
    return ThinkingConfig(thinking_budget=thinking_budget)


def build_agent_generate_content_config(
    model: str | BaseLlm,
    thinking_budget: int | None = None,
) -> GenerateContentConfig | None:
    """Build a GenerateContentConfig with model-appropriate thinking configuration.

    When a ``FallbackModel`` or non-Gemini ``LiteLlm`` instance is supplied,
    return ``None`` so Gemini-specific thinking settings are injected per-model
    inside :class:`ConfiguredGemini` instead of leaking onto non-Gemini backups.
    """
    if isinstance(model, BaseLlm):
        if isinstance(model, (FallbackModel, LiteLlm)):
            return None
        model_name = model.model
    else:
        model_name = model

    thinking_config = build_thinking_config(
        model=model_name, thinking_budget=thinking_budget
    )
    if thinking_config is not None:
        return GenerateContentConfig(thinking_config=thinking_config)
    return None


class ConfiguredGemini(Gemini):
    """Gemini ADK wrapper that applies per-model thinking_config during failover."""

    thinking_budget: int | None = None

    async def generate_content_async(
        self,
        llm_request: "LlmRequest",
        stream: bool = False,
    ) -> AsyncGenerator["LlmResponse", None]:
        """Inject Gemini thinking config if unset before delegating to Gemini."""
        if (
            self.thinking_budget is not None
            and llm_request.config is not None
            and llm_request.config.thinking_config is None
        ):
            thinking_config = build_thinking_config(
                model=self.model, thinking_budget=self.thinking_budget
            )
            if thinking_config is not None:
                llm_request.config.thinking_config = thinking_config

        async for resp in super().generate_content_async(
            llm_request, stream=stream
        ):
            yield resp


def sync_provider_env_vars(settings_obj: Any) -> None:
    """Bridge pydantic Settings API keys into process env vars expected by ADK/LiteLLM.

    Replaces empty or whitespace-only exported environment variables with the
    configured Settings key while preserving any non-empty exported credentials.
    Also bridges ``OPENAI_API_KEY`` when it is a real key (excluding ``"test-key"``).
    """
    for env_key in _PROVIDER_ENV_KEYS:
        val = _clean_setting_str(getattr(settings_obj, env_key, ""))
        if val and not os.environ.get(env_key, "").strip():
            os.environ[env_key] = val

    openai_val = _clean_setting_str(getattr(settings_obj, "OPENAI_API_KEY", ""))
    if (
        openai_val
        and openai_val != "test-key"
        and not os.environ.get("OPENAI_API_KEY", "").strip()
    ):
        os.environ["OPENAI_API_KEY"] = openai_val


def _get_api_key(settings_obj: Any, env_key: str) -> str:
    """Read a provider API key from settings first, falling back to os.environ."""
    return _clean_setting_str(getattr(settings_obj, env_key, "")) or os.environ.get(
        env_key, ""
    ).strip()


def has_credentials_for_model(model_id: str, settings_obj: Any) -> bool:
    """Return True if credentials exist for the provider inferred from ``model_id``."""
    lower = model_id.strip().lower()
    if lower.startswith("cerebras/"):
        return bool(_get_api_key(settings_obj, "CEREBRAS_API_KEY"))
    if lower.startswith("groq/"):
        return bool(_get_api_key(settings_obj, "GROQ_API_KEY"))
    if lower.startswith("openrouter/"):
        return bool(_get_api_key(settings_obj, "OPENROUTER_API_KEY"))
    if lower.startswith("openai/"):
        key = _get_api_key(settings_obj, "OPENAI_API_KEY")
        return bool(key) and key != "test-key"
    if is_gemini_model_name(model_id):
        return bool(_get_api_key(settings_obj, "GOOGLE_API_KEY"))
    return True


def resolve_model_candidates(
    settings_obj: Any,
    override_primary: str = "",
) -> list[str]:
    """Resolve an ordered, deduplicated list of credentialed model IDs.

    When ``LLM_PRIMARY_MODEL`` and ``LLM_FALLBACK_MODELS`` are unset, builds the
    default free-tier chain: Cerebras -> Groq -> Gemini using configured keys.
    """
    sync_provider_env_vars(settings_obj)

    primary = _clean_setting_str(override_primary) or _clean_setting_str(
        getattr(settings_obj, "LLM_PRIMARY_MODEL", "")
    )
    fallbacks_raw = _clean_setting_str(
        getattr(settings_obj, "LLM_FALLBACK_MODELS", "")
    )
    google_model = _clean_setting_str(getattr(settings_obj, "GOOGLE_MODEL_NAME", ""))

    candidates: list[str] = []

    if primary or fallbacks_raw:
        raw_list: list[str] = []
        if primary:
            raw_list.append(primary)
        if fallbacks_raw:
            raw_list.extend(
                item.strip() for item in fallbacks_raw.split(",") if item.strip()
            )
        if (
            google_model
            and has_credentials_for_model(google_model, settings_obj)
            and google_model not in raw_list
        ):
            raw_list.append(google_model)

        seen: set[str] = set()
        for model_id in raw_list:
            if model_id in seen:
                continue
            seen.add(model_id)
            if has_credentials_for_model(model_id, settings_obj):
                candidates.append(model_id)
            else:
                logger.warning(
                    "Skipping LLM model '%s' because its provider API key is not configured",
                    model_id,
                    extra={
                        "json_fields": {
                            "event": "llm_model_skipped",
                            "model": model_id,
                        }
                    },
                )
    else:
        if has_credentials_for_model(DEFAULT_CEREBRAS_MODELS[0], settings_obj):
            candidates.extend(DEFAULT_CEREBRAS_MODELS)
        if has_credentials_for_model(DEFAULT_GROQ_MODELS[0], settings_obj):
            candidates.extend(DEFAULT_GROQ_MODELS)
        if has_credentials_for_model(DEFAULT_GEMINI_FALLBACK_MODEL, settings_obj):
            candidates.append(google_model or DEFAULT_GEMINI_FALLBACK_MODEL)

    if not candidates:
        raise ValueError(
            "No LLM provider configured. Set CEREBRAS_API_KEY, GROQ_API_KEY, "
            "or GOOGLE_API_KEY + GOOGLE_MODEL_NAME."
        )

    return candidates


def _is_cerebras_model(model: Any, custom_llm_provider: Any = None) -> bool:
    """Return True if the request targets Cerebras via model prefix or provider."""
    if isinstance(custom_llm_provider, str) and (
        custom_llm_provider.strip().lower() == "cerebras"
    ):
        return True
    return isinstance(model, str) and model.strip().lower().startswith("cerebras/")


def _sanitize_messages_for_provider(
    model: Any,
    messages: Any,
    custom_llm_provider: Any = None,
) -> Any:
    """Strip message fields unsupported by specific LiteLLM providers.

    Google ADK strips ``reasoning_content`` for Groq but not for Cerebras,
    causing Cerebras to reject multi-turn tool-call histories with HTTP 400
    (``property 'messages.N.assistant.reasoning_content' is unsupported``).
    """
    if not isinstance(messages, list) or not _is_cerebras_model(
        model, custom_llm_provider
    ):
        return messages

    sanitized: list[Any] = []
    for msg in messages:
        if isinstance(msg, dict) and "reasoning_content" in msg:
            sanitized.append(
                {k: v for k, v in msg.items() if k != "reasoning_content"}
            )
        else:
            sanitized.append(msg)
    return sanitized


class SanitizingLiteLLMClient(LiteLLMClient):
    """LiteLLM client wrapper that strips provider-unsupported message fields."""

    async def acompletion(
        self,
        model: Any,
        messages: Any,
        tools: Any,
        **kwargs: Any,
    ) -> Any:
        clean_messages = _sanitize_messages_for_provider(
            model, messages, kwargs.get("custom_llm_provider")
        )
        return await super().acompletion(
            model=model,
            messages=clean_messages,
            tools=tools,
            **kwargs,
        )

    def completion(
        self,
        model: Any,
        messages: Any,
        tools: Any,
        stream: bool = False,
        **kwargs: Any,
    ) -> Any:
        clean_messages = _sanitize_messages_for_provider(
            model, messages, kwargs.get("custom_llm_provider")
        )
        return super().completion(
            model=model,
            messages=clean_messages,
            tools=tools,
            stream=stream,
            **kwargs,
        )


def build_litellm_instance(
    model_id: str,
    timeout: float = 25.0,
    num_retries: int = 1,
) -> LiteLlm:
    """Create a ``LiteLlm`` instance with provider-safe message sanitization."""
    return LiteLlm(
        model=model_id,
        llm_client=SanitizingLiteLLMClient(),
        drop_params=True,
        timeout=timeout,
        num_retries=num_retries,
    )


def _build_gemini_instance(
    model_id: str,
    thinking_budget: int | None,
    timeout: float,
) -> ConfiguredGemini:
    """Create a ConfiguredGemini instance with HTTP request timeout applied."""
    client_kwargs: dict[str, Any] = {}
    if timeout > 0:
        client_kwargs["http_options"] = HttpOptions(timeout=int(timeout * 1000))
    return ConfiguredGemini(
        model=model_id,
        thinking_budget=thinking_budget,
        client_kwargs=client_kwargs,
    )


def build_adk_model(
    candidates: list[str],
    thinking_budget: int | None = None,
    timeout: float = 25.0,
) -> str | BaseLlm:
    """Build an ADK model or ``FallbackModel`` from ordered model IDs.

    Native Gemini models are wrapped in :class:`ConfiguredGemini` so both
    per-model thinking configuration and HTTP timeouts are enforced.
    Non-Gemini providers (including ``cerebras/*``, which is absent from ADK's
    ``LLMRegistry._LAZY_PROVIDERS``) are always wrapped in :class:`LiteLlm`
    with ``drop_params=True``.
    """
    if not candidates:
        raise ValueError("candidates must contain at least one model ID")

    instances: list[str | BaseLlm] = []
    for model_id in candidates:
        if is_gemini_model_name(model_id):
            instances.append(
                _build_gemini_instance(
                    model_id=model_id,
                    thinking_budget=thinking_budget,
                    timeout=timeout,
                )
            )
        else:
            instances.append(
                build_litellm_instance(
                    model_id=model_id,
                    timeout=timeout,
                    num_retries=1,
                )
            )

    if len(instances) == 1:
        return instances[0]

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return FallbackModel(
            models=instances,
            retriable_status_codes=FallbackModel.DEFAULT_STATUS_CODES
            | frozenset({408}),
        )
