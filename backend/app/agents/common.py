"""Common utilities and configuration builders for ADK agents."""

from google.genai.types import GenerateContentConfig, ThinkingConfig, ThinkingLevel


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

    For Gemini 3 models (e.g. gemini-3.5-flash-lite, gemini-3.7-flash),
    thinking_budget is mapped to a model-supported ThinkingLevel because
    integer thinking_budget is not recommended.
    For Gemini 2.5 Pro, thinking_budget=0 is omitted because thinking cannot be disabled.
    For other Gemini 2.x models, thinking_budget is passed directly.
    """
    if thinking_budget is None:
        return None

    model_lower = model.lower()
    if "gemini-3" in model_lower:
        level = _map_budget_to_gemini_3_level(model_lower, thinking_budget)
        return ThinkingConfig(thinking_level=level) if level is not None else None
    if "gemini-2.5-pro" in model_lower and thinking_budget == 0:
        return None
    return ThinkingConfig(thinking_budget=thinking_budget)


def build_agent_generate_content_config(
    model: str,
    thinking_budget: int | None = None,
) -> GenerateContentConfig | None:
    """Build a GenerateContentConfig with model-appropriate thinking configuration."""
    thinking_config = build_thinking_config(model=model, thinking_budget=thinking_budget)
    if thinking_config is not None:
        return GenerateContentConfig(thinking_config=thinking_config)
    return None
