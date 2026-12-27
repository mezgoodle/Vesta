"""
ADK integration service — replaces the monolithic ``LLMService``.

This service orchestrates Vesta's unified single-agent system by:
1. Resolving the multi-provider ADK model chain (Cerebras -> Groq -> Gemini)
   via ``FallbackModel`` + ``LiteLlm`` / ``ConfiguredGemini``.
2. Creating per-request tool closures bound to ``user_id`` / ``db`` and
   attaching all 13 tools directly to ``VestaRootAgent``.
3. Running the root agent via ADK's ``InMemoryRunner``.
4. Extracting the final text response and logging tool calls & token usage to GCP.

The ``generate_session_summary`` method uses a standalone ``SummaryAgent``
for rolling conversation summaries (invoked by background tasks).
"""

import datetime
import logging
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from google.adk.events import Event
from google.adk.runners import InMemoryRunner
from google.genai import types
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.common import (
    _clean_setting_str,
    build_adk_model,
    resolve_model_candidates,
)
from app.agents.root_agent import create_root_agent
from app.agents.summary_agent import create_summary_agent
from app.core.config import settings
from app.services.gemini_tools import (
    build_personalized_prompt,
    create_tools,
    flatten_tools,
)

if TYPE_CHECKING:
    from app.models.chat import ChatHistory

logger = logging.getLogger(__name__)

# ADK uses a fixed app_name / user_id pair to scope sessions.
_ADK_APP_NAME = "vesta"


def _safe_int(val: object) -> int:
    """Extract an integer token count safely (ignoring bools and MagicMocks)."""
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


def _extract_visible_text(parts: list) -> str:
    """Extract non-thought text from ADK content parts.

    Reasoning models (e.g. Cerebras ``gpt-oss-120b``, Gemini thinking models)
    emit internal chain-of-thought parts with ``thought=True`` alongside the
    user-facing answer. Exclude those parts so internal reasoning never leaks
    into chat replies, summaries, or persisted history.
    """
    text_parts = [
        p.text
        for p in parts
        if hasattr(p, "text") and p.text and getattr(p, "thought", None) is not True
    ]
    return "\n".join(text_parts)


class ADKService:
    """Service for interacting with the Vesta single-agent system via Google ADK."""

    def __init__(self) -> None:
        """
        Initialize the ADK Service with multi-provider fallback support.

        Raises:
            ValueError: If no LLM provider credentials are configured.
        """
        raw_budget = getattr(settings, "GEMINI_THINKING_BUDGET", 0)
        self.thinking_budget = (
            raw_budget
            if isinstance(raw_budget, int) and not isinstance(raw_budget, bool)
            else 0
        )

        raw_timeout = getattr(settings, "LLM_REQUEST_TIMEOUT_SECONDS", 25.0)
        timeout = (
            float(raw_timeout)
            if isinstance(raw_timeout, (int, float))
            and not isinstance(raw_timeout, bool)
            else 25.0
        )

        self.model_candidates = resolve_model_candidates(settings)
        self.model = self.model_candidates[0]
        self.adk_model = build_adk_model(
            self.model_candidates,
            thinking_budget=self.thinking_budget,
            timeout=timeout,
        )

        summary_override = _clean_setting_str(
            getattr(settings, "LLM_SUMMARY_MODEL", "")
        )
        summary_candidates = (
            resolve_model_candidates(settings, override_primary=summary_override)
            if summary_override
            else self.model_candidates
        )
        self.summary_adk_model = build_adk_model(
            summary_candidates,
            thinking_budget=self.thinking_budget,
            timeout=timeout,
        )

    # ------------------------------------------------------------------ #
    # Main chat flow                                                      #
    # ------------------------------------------------------------------ #

    async def process_chat(
        self,
        user_text: str,
        history_records: list["ChatHistory"],
        user_id: int,
        db: AsyncSession,
        session_summary: str | None = None,
    ) -> str:
        """
        Process a chat message through the unified single-agent system.

        Steps:
            1. Create request-scoped tools (bound to ``user_id`` / ``db``).
            2. Flatten all tool groups and attach directly to ``VestaRootAgent``.
            3. Convert DB history to ADK-compatible content.
            4. Create an ephemeral ADK session and runner.
            5. Run the root agent and collect events + token usage.
            6. Extract and return the final text response.

        Args:
            user_text: The user's message.
            history_records: List of ChatHistory DB records (oldest -> newest).
            user_id: The authenticated user's ID.
            db: Database session.
            session_summary: Optional rolling summary of the conversation.

        Returns:
            The assistant's response text.

        Raises:
            Exception: If the agent invocation fails.
        """
        try:
            # 1. Create tools bound to this request's context and flatten them
            tool_groups = create_tools(user_id=user_id, db=db)
            all_tools = flatten_tools(tool_groups)

            # Calculate current time for Europe/Kyiv timezone
            tz = ZoneInfo("Europe/Kyiv")
            now = datetime.datetime.now(tz)
            current_time_str = now.strftime("%Y-%m-%d %H:%M (%A)")

            # 2. Build unified single-agent prompt and root agent
            system_instruction = await build_personalized_prompt(
                db=db,
                user_id=user_id,
                session_summary=session_summary,
                current_time_str=current_time_str,
            )

            root_agent = create_root_agent(
                system_instruction=system_instruction,
                model=self.adk_model,
                tools=all_tools,
                thinking_budget=self.thinking_budget,
            )

            # 3. Convert DB history to ADK content
            history_content = self._map_history_to_content(history_records)

            # 4. Create ephemeral runner + session
            runner = InMemoryRunner(
                agent=root_agent,
                app_name=_ADK_APP_NAME,
            )

            # Create a session and pre-populate with conversation history
            adk_user_id = f"user-{user_id}"
            session = await runner.session_service.create_session(
                app_name=_ADK_APP_NAME,
                user_id=adk_user_id,
            )

            # Inject history into the session events so the agent has context
            if history_content:
                for i, content in enumerate(history_content):
                    event = Event(
                        invocation_id=f"history-{i}",
                        author=content.role
                        if content.role != "model"
                        else root_agent.name,
                        content=content,
                    )
                    await runner.session_service.append_event(
                        session=session, event=event
                    )

            # 5. Run the root agent with the new user message
            final_response = ""
            usage_by_model: dict[str, dict[str, int]] = {}
            tool_calls_by_model: dict[str, int] = {}

            new_content = types.Content(
                role="user",
                parts=[types.Part(text=user_text)],
            )

            sub_agent_names = {
                a.name for a in getattr(root_agent, "sub_agents", []) or []
            }

            try:
                async for event in runner.run_async(
                    user_id=adk_user_id,
                    session_id=session.id,
                    new_message=new_content,
                ):
                    # Log agent delegations if any sub-agents exist
                    if event.author and event.author in sub_agent_names:
                        self._log_agent_delegation(event.author)

                    # Attribute token usage and tool calls to the event's producing model
                    event_model = getattr(event, "model_version", None)
                    producing_model = (
                        event_model
                        if isinstance(event_model, str) and event_model
                        else self.model
                    )

                    usage = getattr(event, "usage_metadata", None)
                    if usage is not None:
                        p_tok = _safe_int(getattr(usage, "prompt_token_count", 0))
                        c_tok = _safe_int(getattr(usage, "candidates_token_count", 0))
                        t_tok = _safe_int(getattr(usage, "total_token_count", 0))
                        if p_tok or c_tok or t_tok:
                            bucket = usage_by_model.setdefault(
                                producing_model,
                                {
                                    "prompt_tokens": 0,
                                    "completion_tokens": 0,
                                    "total_tokens": 0,
                                },
                            )
                            bucket["prompt_tokens"] += p_tok
                            bucket["completion_tokens"] += c_tok
                            bucket["total_tokens"] += t_tok or (p_tok + c_tok)

                    # Log tool calls if present
                    if event.content and event.content.parts:
                        for part in event.content.parts:
                            if hasattr(part, "function_call") and part.function_call:
                                tool_calls_by_model[producing_model] = (
                                    tool_calls_by_model.get(producing_model, 0) + 1
                                )
                                self._log_function_call(part.function_call)

                    # Capture the final text response
                    if (
                        event.is_final_response()
                        and event.content
                        and event.content.parts
                    ):
                        visible_text = _extract_visible_text(event.content.parts)
                        if visible_text:
                            final_response = visible_text
            finally:
                self._flush_usage_logs(
                    operation="process_chat",
                    usage_by_model=usage_by_model,
                    tool_calls_by_model=tool_calls_by_model,
                )

            if final_response:
                return final_response
            else:
                return "I couldn't generate a response. Please try again."

        except Exception:
            logger.error(
                "ADK agent error",
                extra={"json_fields": {"event": "adk_error"}},
            )
            raise

    # ------------------------------------------------------------------ #
    # Session summary generation                                          #
    # ------------------------------------------------------------------ #

    async def generate_session_summary(
        self,
        current_summary: str | None,
        recent_messages: list["ChatHistory"],
    ) -> str:
        """
        Generate an updated rolling summary of the conversation.

        Uses a standalone ``SummaryAgent`` (not part of the root hierarchy)
        to produce a concise summary from the existing summary and recent
        messages.

        Args:
            current_summary: The existing summary (may be None for first summary).
            recent_messages: The most recent ChatHistory records to fold in.

        Returns:
            An updated concise summary string.
        """
        formatted_messages = "\n".join(
            f"{msg.role}: {msg.content}" for msg in recent_messages
        )
        current_summary_text = current_summary or "No previous summary."
        fallback_summary = current_summary or ""

        prompt = (
            f"Here is the current summary of the conversation: {current_summary_text}.\n"
            f"Here are the newest messages:\n{formatted_messages}\n"
            f"Write an updated, concise summary including all important facts and context."
        )

        usage_by_model: dict[str, dict[str, int]] = {}
        try:
            summary_agent = create_summary_agent(
                model=self.summary_adk_model,
                thinking_budget=self.thinking_budget,
            )
            runner = InMemoryRunner(
                agent=summary_agent,
                app_name=_ADK_APP_NAME,
            )

            session = await runner.session_service.create_session(
                app_name=_ADK_APP_NAME,
                user_id="system-summary",
            )

            new_content = types.Content(
                role="user",
                parts=[types.Part(text=prompt)],
            )

            final_response = ""

            try:
                async for event in runner.run_async(
                    user_id="system-summary",
                    session_id=session.id,
                    new_message=new_content,
                ):
                    event_model = getattr(event, "model_version", None)
                    producing_model = (
                        event_model
                        if isinstance(event_model, str) and event_model
                        else self.model
                    )

                    usage = getattr(event, "usage_metadata", None)
                    if usage is not None:
                        p_tok = _safe_int(getattr(usage, "prompt_token_count", 0))
                        c_tok = _safe_int(getattr(usage, "candidates_token_count", 0))
                        t_tok = _safe_int(getattr(usage, "total_token_count", 0))
                        if p_tok or c_tok or t_tok:
                            bucket = usage_by_model.setdefault(
                                producing_model,
                                {
                                    "prompt_tokens": 0,
                                    "completion_tokens": 0,
                                    "total_tokens": 0,
                                },
                            )
                            bucket["prompt_tokens"] += p_tok
                            bucket["completion_tokens"] += c_tok
                            bucket["total_tokens"] += t_tok or (p_tok + c_tok)

                    if (
                        event.is_final_response()
                        and event.content
                        and event.content.parts
                    ):
                        visible_text = _extract_visible_text(event.content.parts)
                        if visible_text:
                            final_response = visible_text
            finally:
                self._flush_usage_logs(
                    operation="session_summary",
                    usage_by_model=usage_by_model,
                    tool_calls_by_model={},
                )

            return final_response or fallback_summary

        except Exception:
            logger.error(
                "Failed to generate session summary via ADK",
                extra={"json_fields": {"event": "summary_error"}},
            )
            return fallback_summary

    # ------------------------------------------------------------------ #
    # Internal helpers                                                    #
    # ------------------------------------------------------------------ #

    def _map_history_to_content(
        self, history_records: list["ChatHistory"]
    ) -> list[types.Content]:
        """
        Convert DB chat history to Gemini Content format.

        Maps:
        - DB role "model" -> Gemini role "model"
        - DB role "user"  -> Gemini role "user"

        Args:
            history_records: List of ChatHistory DB records.

        Returns:
            List of Gemini Content objects.
        """
        mapped = []
        for record in history_records:
            mapped.append(
                types.Content(
                    role=record.role,
                    parts=[types.Part(text=record.content)],
                )
            )
        return mapped

    def _log_function_call(self, function_call) -> None:
        """Log a tool/function call to GCP."""
        args = getattr(function_call, "args", {}) or {}
        logger.info(
            "ADK function call",
            extra={
                "json_fields": {
                    "event": "adk_function_call",
                    "function_name": function_call.name,
                    "function_arg_keys": list(args.keys())
                    if isinstance(args, dict)
                    else [],
                    "function_args_size": len(str(args)),
                }
            },
        )

    def _log_agent_delegation(self, agent_name: str) -> None:
        """Log an agent delegation event to GCP."""
        logger.info(
            "ADK agent delegation",
            extra={
                "json_fields": {
                    "event": "adk_delegation",
                    "delegated_to": agent_name,
                }
            },
        )

    def _flush_usage_logs(
        self,
        operation: str,
        usage_by_model: dict[str, dict[str, int]],
        tool_calls_by_model: dict[str, int],
    ) -> None:
        """Emit one structured usage log per model that produced events."""
        all_models = list(dict.fromkeys([*usage_by_model.keys(), *tool_calls_by_model.keys()]))
        for producing_model in all_models:
            bucket = usage_by_model.get(
                producing_model,
                {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            )
            self._log_llm_usage(
                operation=operation,
                resolved_model=producing_model,
                prompt_tokens=bucket["prompt_tokens"],
                completion_tokens=bucket["completion_tokens"],
                total_tokens=bucket["total_tokens"],
                tool_calls_count=tool_calls_by_model.get(producing_model, 0),
            )

    def _log_llm_usage(
        self,
        operation: str,
        resolved_model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        tool_calls_count: int,
    ) -> None:
        """Log structured LLM token usage statistics to GCP."""
        logger.info(
            "ADK LLM usage",
            extra={
                "json_fields": {
                    "event": "adk_llm_usage",
                    "operation": operation,
                    "model": resolved_model,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "tool_calls_count": tool_calls_count,
                }
            },
        )


# ------------------------------------------------------------------ #
# FastAPI dependency                                                   #
# ------------------------------------------------------------------ #


async def adk_service():
    """FastAPI dependency that yields an ADKService instance."""
    yield ADKService()
