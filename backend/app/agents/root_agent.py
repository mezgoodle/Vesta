"""
Root Vesta agent — unified single-agent assistant with direct tool access.

Previously Vesta used a multi-agent delegation tree (Root -> WeatherAgent,
SecretaryAgent, KnowledgeAgent), which multiplied LLM round trips and caused
routing errors on weaker models. All 13 tools are now attached directly to
``VestaRootAgent`` so most user requests complete in 1-2 LLM calls.
"""

from collections.abc import Callable

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm

from app.agents.common import build_agent_generate_content_config


def create_root_agent(
    system_instruction: str,
    model: str | BaseLlm,
    tools: list[Callable] | None = None,
    sub_agents: list[LlmAgent] | None = None,
    thinking_budget: int | None = None,
) -> LlmAgent:
    """
    Create the unified Vesta root agent.

    Args:
        system_instruction: The dynamic system prompt (includes current time,
                            tool guidelines, Telegram HTML rules, conversation
                            summary, and personalized user memory).
        model: Model name string or ADK ``BaseLlm`` instance (e.g. ``LiteLlm``
               or ``FallbackModel``).
        tools: List of request-scoped tool callables attached directly to the agent.
        sub_agents: Optional list of sub-agents (defaults to none in single-agent mode).
        thinking_budget: Optional Gemini thinking budget.

    Returns:
        A configured ``LlmAgent`` that acts as the entry-point for all
        user interactions.
    """
    generate_content_config = build_agent_generate_content_config(
        model=model, thinking_budget=thinking_budget
    )

    return LlmAgent(
        name="VestaRootAgent",
        model=model,
        description="Unified personal AI assistant for the Vesta smart home system.",
        instruction=system_instruction,
        sub_agents=sub_agents or [],
        tools=tools or [],
        generate_content_config=generate_content_config,
    )
