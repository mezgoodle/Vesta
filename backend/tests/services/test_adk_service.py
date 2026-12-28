"""Tests for the ADK integration service (adk_service.py) and model resolution."""

from unittest.mock import AsyncMock, MagicMock, patch

from google.adk.models import FallbackModel
from google.adk.models.lite_llm import LiteLlm
from google.genai.types import ThinkingLevel
import pytest

from app.agents.common import (
    ConfiguredGemini,
    SanitizingLiteLLMClient,
    build_adk_model,
    build_agent_generate_content_config,
    build_thinking_config,
    is_gemini_model_name,
    resolve_model_candidates,
)
from app.models.chat import ChatHistory
from app.services.adk_service import ADKService


@pytest.fixture
def mock_settings():
    with patch("app.services.adk_service.settings") as mock_s:
        mock_s.GOOGLE_API_KEY = "test-key"
        mock_s.GOOGLE_MODEL_NAME = "gemini-test"
        mock_s.GEMINI_THINKING_BUDGET = 0
        mock_s.CEREBRAS_API_KEY = ""
        mock_s.GROQ_API_KEY = ""
        mock_s.OPENROUTER_API_KEY = ""
        mock_s.OPENAI_API_KEY = "test-key"
        mock_s.LLM_PRIMARY_MODEL = ""
        mock_s.LLM_FALLBACK_MODELS = ""
        mock_s.LLM_SUMMARY_MODEL = ""
        mock_s.LLM_REQUEST_TIMEOUT_SECONDS = 25.0
        mock_s.SYSTEM_INSTRUCTION = "You are Vesta."
        yield mock_s


@pytest.fixture
def adk_svc(mock_settings, monkeypatch):
    for env_key in (
        "CEREBRAS_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)
    return ADKService()


def _make_runner_mock(events_to_yield):
    """
    Helper: build a MagicMock InMemoryRunner that yields the given events
    from run_async and exposes a mock session_service.
    """
    mock_runner = MagicMock()

    mock_session = MagicMock()
    mock_session.id = "test-session-id"
    mock_session.events = []
    mock_runner.session_service = AsyncMock()
    mock_runner.session_service.create_session = AsyncMock(return_value=mock_session)
    mock_runner.session_service.append_event = AsyncMock()

    async def mock_run_async(**kwargs):
        for ev in events_to_yield:
            yield ev

    mock_runner.run_async = mock_run_async

    return mock_runner, mock_session


def _make_fake_settings(**overrides):
    defaults = {
        "GOOGLE_API_KEY": "",
        "GOOGLE_MODEL_NAME": "",
        "CEREBRAS_API_KEY": "",
        "GROQ_API_KEY": "",
        "OPENROUTER_API_KEY": "",
        "OPENAI_API_KEY": "test-key",
        "LLM_PRIMARY_MODEL": "",
        "LLM_FALLBACK_MODELS": "",
        "LLM_SUMMARY_MODEL": "",
        "LLM_REQUEST_TIMEOUT_SECONDS": 25.0,
        "GEMINI_THINKING_BUDGET": 0,
    }
    defaults.update(overrides)
    return MagicMock(**defaults)


# ------------------------------------------------------------------ #
# process_chat                                                        #
# ------------------------------------------------------------------ #


class TestProcessChat:
    @pytest.mark.asyncio
    async def test_returns_final_response_and_flattens_tools(self, adk_svc):
        """process_chat attaches all flattened tool groups directly to root agent."""
        db = AsyncMock()
        history = [
            ChatHistory(role="user", content="Hi"),
            ChatHistory(role="model", content="Hello!"),
        ]

        mock_event = MagicMock()
        mock_event.is_final_response.return_value = True
        mock_event.author = "VestaRootAgent"
        mock_event.model_version = "cerebras/gpt-oss-120b"
        mock_event.usage_metadata = MagicMock(
            prompt_token_count=120,
            candidates_token_count=30,
            total_token_count=150,
        )
        mock_part = MagicMock()
        mock_part.text = "I'm doing well, thank you!"
        mock_part.function_call = None
        mock_event.content = MagicMock()
        mock_event.content.parts = [mock_part]

        mock_runner, _ = _make_runner_mock([mock_event])

        w_tool = AsyncMock()
        c_tool = AsyncMock()
        e_tool = AsyncMock()
        t_tool = AsyncMock()
        k_tool = AsyncMock()
        m_tool = AsyncMock()

        with (
            patch("app.services.adk_service.create_tools") as mock_create_tools,
            patch("app.services.adk_service.create_root_agent") as mock_create_root,
            patch(
                "app.services.adk_service.build_personalized_prompt",
                new_callable=AsyncMock,
                return_value="system prompt",
            ),
            patch("app.services.adk_service.InMemoryRunner", return_value=mock_runner),
            patch.object(adk_svc, "_log_llm_usage") as mock_log_usage,
        ):
            mock_create_tools.return_value = {
                "weather": [w_tool],
                "calendar": [c_tool],
                "email": [e_tool],
                "tasks": [t_tool],
                "knowledge": [k_tool],
                "memory": [m_tool],
            }
            mock_root = MagicMock()
            mock_root.name = "VestaRootAgent"
            mock_root.sub_agents = []
            mock_create_root.return_value = mock_root

            result = await adk_svc.process_chat(
                user_text="How are you?",
                history_records=history,
                user_id=1,
                db=db,
            )

            assert result == "I'm doing well, thank you!"
            passed_tools = mock_create_root.call_args.kwargs["tools"]
            assert passed_tools == [w_tool, c_tool, e_tool, t_tool, k_tool, m_tool]
            mock_log_usage.assert_called_once_with(
                operation="process_chat",
                resolved_model="cerebras/gpt-oss-120b",
                prompt_tokens=120,
                completion_tokens=30,
                total_tokens=150,
                tool_calls_count=0,
            )

    @pytest.mark.asyncio
    async def test_returns_fallback_on_empty_response(self, adk_svc):
        """process_chat returns fallback if no text in events."""
        db = AsyncMock()

        mock_event = MagicMock()
        mock_event.is_final_response.return_value = False
        mock_event.author = "VestaRootAgent"
        mock_event.content = None
        mock_event.usage_metadata = None
        mock_event.model_version = None

        mock_runner, _ = _make_runner_mock([mock_event])

        with (
            patch("app.services.adk_service.create_tools") as mock_ct,
            patch("app.services.adk_service.create_root_agent") as mock_create_root,
            patch(
                "app.services.adk_service.build_personalized_prompt",
                new_callable=AsyncMock,
            ),
            patch("app.services.adk_service.InMemoryRunner", return_value=mock_runner),
        ):
            mock_ct.return_value = {
                "weather": [],
                "calendar": [],
                "email": [],
                "tasks": [],
                "knowledge": [],
                "memory": [],
            }
            mock_root = MagicMock()
            mock_root.name = "VestaRootAgent"
            mock_root.sub_agents = []
            mock_create_root.return_value = mock_root

            result = await adk_svc.process_chat(
                user_text="Hello", history_records=[], user_id=1, db=db
            )

            assert result == "I couldn't generate a response. Please try again."

    @pytest.mark.asyncio
    async def test_logs_tool_calls_and_usage(self, adk_svc):
        """process_chat logs function calls and structured token usage."""
        db = AsyncMock()

        mock_fc = MagicMock()
        mock_fc.name = "get_weather_info"
        mock_fc.args = {"city": "Kyiv"}

        mock_part_fc = MagicMock()
        mock_part_fc.function_call = mock_fc
        mock_part_fc.text = None

        mock_event_fc = MagicMock()
        mock_event_fc.is_final_response.return_value = False
        mock_event_fc.author = "VestaRootAgent"
        mock_event_fc.model_version = "gemini-test"
        mock_event_fc.usage_metadata = MagicMock(
            prompt_token_count=200,
            candidates_token_count=25,
            total_token_count=225,
        )
        mock_event_fc.content = MagicMock()
        mock_event_fc.content.parts = [mock_part_fc]

        mock_part_text = MagicMock()
        mock_part_text.text = "Weather is sunny."
        mock_part_text.function_call = None

        mock_event_final = MagicMock()
        mock_event_final.is_final_response.return_value = True
        mock_event_final.author = "VestaRootAgent"
        mock_event_final.model_version = "gemini-test"
        mock_event_final.usage_metadata = MagicMock(
            prompt_token_count=240,
            candidates_token_count=40,
            total_token_count=280,
        )
        mock_event_final.content = MagicMock()
        mock_event_final.content.parts = [mock_part_text]

        mock_runner, _ = _make_runner_mock([mock_event_fc, mock_event_final])

        with (
            patch("app.services.adk_service.create_tools") as mock_ct,
            patch("app.services.adk_service.create_root_agent") as mock_create_root,
            patch(
                "app.services.adk_service.build_personalized_prompt",
                new_callable=AsyncMock,
            ),
            patch("app.services.adk_service.InMemoryRunner", return_value=mock_runner),
            patch.object(adk_svc, "_log_function_call") as mock_log_fc,
            patch.object(adk_svc, "_log_llm_usage") as mock_log_usage,
        ):
            mock_ct.return_value = {
                "weather": [],
                "calendar": [],
                "email": [],
                "tasks": [],
                "knowledge": [],
                "memory": [],
            }

            mock_root = MagicMock()
            mock_root.name = "VestaRootAgent"
            mock_root.sub_agents = []
            mock_create_root.return_value = mock_root

            result = await adk_svc.process_chat(
                user_text="Weather in Kyiv",
                history_records=[],
                user_id=1,
                db=db,
            )

            assert result == "Weather is sunny."
            mock_log_fc.assert_called_once_with(mock_fc)
            mock_log_usage.assert_called_once_with(
                operation="process_chat",
                resolved_model="gemini-test",
                prompt_tokens=440,
                completion_tokens=65,
                total_tokens=505,
                tool_calls_count=1,
            )


# ------------------------------------------------------------------ #
# generate_session_summary                                            #
# ------------------------------------------------------------------ #


class TestGenerateSessionSummary:
    @pytest.mark.asyncio
    async def test_returns_summary_text(self, adk_svc):
        """generate_session_summary returns the agent's response text and logs usage."""
        messages = [
            ChatHistory(role="user", content="Tell me about Python."),
            ChatHistory(role="model", content="Python is a programming language."),
        ]

        mock_part = MagicMock()
        mock_part.text = "User discussed Python programming."

        mock_event = MagicMock()
        mock_event.is_final_response.return_value = True
        mock_event.model_version = "gemini-test"
        mock_event.usage_metadata = MagicMock(
            prompt_token_count=80,
            candidates_token_count=20,
            total_token_count=100,
        )
        mock_event.content = MagicMock()
        mock_event.content.parts = [mock_part]

        mock_runner, _ = _make_runner_mock([mock_event])

        with (
            patch("app.services.adk_service.create_summary_agent"),
            patch("app.services.adk_service.InMemoryRunner", return_value=mock_runner),
            patch.object(adk_svc, "_log_llm_usage") as mock_log_usage,
        ):
            result = await adk_svc.generate_session_summary(
                current_summary=None,
                recent_messages=messages,
            )

            assert result == "User discussed Python programming."
            mock_log_usage.assert_called_once_with(
                operation="session_summary",
                resolved_model="gemini-test",
                prompt_tokens=80,
                completion_tokens=20,
                total_tokens=100,
                tool_calls_count=0,
            )

    @pytest.mark.asyncio
    async def test_returns_fallback_on_error(self, adk_svc):
        """On error, returns existing summary."""
        with patch(
            "app.services.adk_service.create_summary_agent",
            side_effect=Exception("boom"),
        ):
            result = await adk_svc.generate_session_summary(
                current_summary="Existing summary.",
                recent_messages=[ChatHistory(role="user", content="Hi")],
            )

            assert result == "Existing summary."

    @pytest.mark.asyncio
    async def test_returns_empty_string_when_no_summary_and_error(self, adk_svc):
        """On error with no existing summary, returns empty string."""
        with patch(
            "app.services.adk_service.create_summary_agent",
            side_effect=Exception("boom"),
        ):
            result = await adk_svc.generate_session_summary(
                current_summary=None,
                recent_messages=[ChatHistory(role="user", content="Hi")],
            )

            assert result == ""


# ------------------------------------------------------------------ #
# History mapping                                                     #
# ------------------------------------------------------------------ #


class TestMapHistory:
    def test_maps_roles_correctly(self, adk_svc):
        history = [
            ChatHistory(role="user", content="Hello"),
            ChatHistory(role="model", content="Hi there"),
        ]

        result = adk_svc._map_history_to_content(history)

        assert len(result) == 2
        assert result[0].role == "user"
        assert result[0].parts[0].text == "Hello"
        assert result[1].role == "model"
        assert result[1].parts[0].text == "Hi there"

    def test_empty_history(self, adk_svc):
        result = adk_svc._map_history_to_content([])
        assert result == []


# ------------------------------------------------------------------ #
# Model resolution & fallback chain                                   #
# ------------------------------------------------------------------ #


class TestModelResolutionAndFallback:
    @pytest.fixture(autouse=True)
    def clear_provider_env(self, monkeypatch):
        for env_key in (
            "GOOGLE_API_KEY",
            "CEREBRAS_API_KEY",
            "GROQ_API_KEY",
            "OPENROUTER_API_KEY",
            "OPENAI_API_KEY",
        ):
            monkeypatch.delenv(env_key, raising=False)

    def test_auto_chain_cerebras_groq_gemini(self):
        fake = _make_fake_settings(
            CEREBRAS_API_KEY="csk-test",
            GROQ_API_KEY="gsk-test",
            GOOGLE_API_KEY="gai-test",
            GOOGLE_MODEL_NAME="gemini-3.5-flash",
        )
        candidates = resolve_model_candidates(fake)
        assert candidates == [
            "cerebras/gpt-oss-120b",
            "cerebras/qwen-3.8-27b",
            "groq/openai/gpt-oss-120b",
            "groq/llama-3.3-70b-versatile",
            "gemini-3.5-flash",
        ]

        model = build_adk_model(candidates, thinking_budget=0, timeout=20.0)
        assert isinstance(model, FallbackModel)
        assert len(model.models) == 5
        assert isinstance(model.models[0], LiteLlm)
        assert model.models[0].model == "cerebras/gpt-oss-120b"
        assert isinstance(model.models[1], LiteLlm)
        assert model.models[1].model == "cerebras/qwen-3.8-27b"
        assert isinstance(model.models[2], LiteLlm)
        assert model.models[2].model == "groq/openai/gpt-oss-120b"
        assert isinstance(model.models[3], LiteLlm)
        assert model.models[3].model == "groq/llama-3.3-70b-versatile"
        assert isinstance(model.models[4], ConfiguredGemini)
        assert model.models[4].model == "gemini-3.5-flash"
        assert 408 in model.retriable_status_codes
        assert 429 in model.retriable_status_codes

    def test_single_gemini_returns_configured_gemini_with_timeout(self):
        fake = _make_fake_settings(
            GOOGLE_API_KEY="gai-test",
            GOOGLE_MODEL_NAME="gemini-test",
        )
        candidates = resolve_model_candidates(fake)
        assert candidates == ["gemini-test"]
        model = build_adk_model(candidates, thinking_budget=0, timeout=15.0)
        assert isinstance(model, ConfiguredGemini)
        assert model.model == "gemini-test"
        assert model.client_kwargs["http_options"].timeout == 15000

    def test_sync_provider_env_vars_replaces_empty_preserves_nonempty(self, monkeypatch):
        from app.agents.common import sync_provider_env_vars

        monkeypatch.setenv("CEREBRAS_API_KEY", "   ")
        monkeypatch.setenv("GROQ_API_KEY", "existing-groq-key")
        fake = _make_fake_settings(
            CEREBRAS_API_KEY="from-settings-cerebras",
            GROQ_API_KEY="from-settings-groq",
        )
        sync_provider_env_vars(fake)

        import os

        assert os.environ["CEREBRAS_API_KEY"] == "from-settings-cerebras"
        assert os.environ["GROQ_API_KEY"] == "existing-groq-key"

    def test_explicit_primary_and_fallbacks_skip_uncredentialed(self):
        fake = _make_fake_settings(
            CEREBRAS_API_KEY="csk-test",
            GOOGLE_API_KEY="gai-test",
            GOOGLE_MODEL_NAME="gemini-3.5-flash",
            LLM_PRIMARY_MODEL="cerebras/qwen-3.8-27b",
            LLM_FALLBACK_MODELS="groq/llama-3.3-70b-versatile,openrouter/meta-llama/llama-3.3-70b:free",
        )
        candidates = resolve_model_candidates(fake)
        assert candidates == ["cerebras/qwen-3.8-27b", "gemini-3.5-flash"]

    def test_raises_when_no_provider_configured(self):
        fake = _make_fake_settings()
        with pytest.raises(ValueError, match="No LLM provider configured"):
            resolve_model_candidates(fake)

    def test_is_gemini_model_name(self):
        assert is_gemini_model_name("gemini-3.5-flash") is True
        assert is_gemini_model_name("gemma-4-31b") is True
        assert is_gemini_model_name("cerebras/gpt-oss-120b") is False
        assert is_gemini_model_name("groq/openai/gpt-oss-120b") is False
        assert is_gemini_model_name("openrouter/google/gemini-2.0-flash:free") is False

    @pytest.mark.asyncio
    async def test_process_chat_attributes_usage_per_model_across_failover(self, adk_svc):
        """Token usage is attributed separately to each producing model on failover."""
        db = AsyncMock()

        mock_fc = MagicMock()
        mock_fc.name = "get_weather_info"
        mock_fc.args = {"city": "Kyiv"}

        ev1 = MagicMock()
        ev1.is_final_response.return_value = False
        ev1.author = "VestaRootAgent"
        ev1.model_version = "cerebras/gpt-oss-120b"
        ev1.usage_metadata = MagicMock(
            prompt_token_count=100,
            candidates_token_count=20,
            total_token_count=120,
        )
        ev1.content = MagicMock(parts=[MagicMock(function_call=mock_fc, text=None)])

        ev2 = MagicMock()
        ev2.is_final_response.return_value = True
        ev2.author = "VestaRootAgent"
        ev2.model_version = "groq/llama-3.3-70b-versatile"
        ev2.usage_metadata = MagicMock(
            prompt_token_count=150,
            candidates_token_count=35,
            total_token_count=185,
        )
        ev2.content = MagicMock(
            parts=[MagicMock(function_call=None, text="Sunny in Kyiv!")]
        )

        mock_runner, _ = _make_runner_mock([ev1, ev2])

        with (
            patch("app.services.adk_service.create_tools", return_value={}),
            patch("app.services.adk_service.create_root_agent") as mock_create_root,
            patch(
                "app.services.adk_service.build_personalized_prompt",
                new_callable=AsyncMock,
                return_value="prompt",
            ),
            patch("app.services.adk_service.InMemoryRunner", return_value=mock_runner),
            patch.object(adk_svc, "_log_llm_usage") as mock_log_usage,
        ):
            mock_create_root.return_value = MagicMock(
                name="VestaRootAgent", sub_agents=[]
            )
            result = await adk_svc.process_chat(
                user_text="Weather?", history_records=[], user_id=1, db=db
            )

        assert result == "Sunny in Kyiv!"
        assert mock_log_usage.call_count == 2
        mock_log_usage.assert_any_call(
            operation="process_chat",
            resolved_model="cerebras/gpt-oss-120b",
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            tool_calls_count=1,
        )
        mock_log_usage.assert_any_call(
            operation="process_chat",
            resolved_model="groq/llama-3.3-70b-versatile",
            prompt_tokens=150,
            completion_tokens=35,
            total_tokens=185,
            tool_calls_count=0,
        )

    @pytest.mark.asyncio
    async def test_process_chat_flushes_usage_when_later_turn_fails(self, adk_svc):
        """Usage from completed turns is still logged if a subsequent turn raises."""
        db = AsyncMock()
        ev1 = MagicMock()
        ev1.is_final_response.return_value = False
        ev1.author = "VestaRootAgent"
        ev1.model_version = "cerebras/gpt-oss-120b"
        ev1.usage_metadata = MagicMock(
            prompt_token_count=90,
            candidates_token_count=10,
            total_token_count=100,
        )
        ev1.content = MagicMock(parts=[])

        mock_runner = MagicMock()
        mock_session = MagicMock(id="s1")
        mock_runner.session_service = AsyncMock()
        mock_runner.session_service.create_session = AsyncMock(return_value=mock_session)

        async def failing_run_async(**kwargs):
            yield ev1
            raise RuntimeError("mid-run failure")

        mock_runner.run_async = failing_run_async

        with (
            patch("app.services.adk_service.create_tools", return_value={}),
            patch("app.services.adk_service.create_root_agent") as mock_create_root,
            patch(
                "app.services.adk_service.build_personalized_prompt",
                new_callable=AsyncMock,
                return_value="prompt",
            ),
            patch("app.services.adk_service.InMemoryRunner", return_value=mock_runner),
            patch.object(adk_svc, "_log_llm_usage") as mock_log_usage,
        ):
            mock_create_root.return_value = MagicMock(
                name="VestaRootAgent", sub_agents=[]
            )
            with pytest.raises(RuntimeError, match="mid-run failure"):
                await adk_svc.process_chat(
                    user_text="Hi", history_records=[], user_id=1, db=db
                )

        mock_log_usage.assert_called_once_with(
            operation="process_chat",
            resolved_model="cerebras/gpt-oss-120b",
            prompt_tokens=90,
            completion_tokens=10,
            total_tokens=100,
            tool_calls_count=0,
        )


# ------------------------------------------------------------------ #
# Thinking budget configuration                                       #
# ------------------------------------------------------------------ #


class TestAgentThinkingBudget:
    def test_agents_gemini_2_thinking_budget(self):
        from app.agents.root_agent import create_root_agent
        from app.agents.summary_agent import create_summary_agent

        summary = create_summary_agent(model="gemini-2.5-flash", thinking_budget=0)
        assert summary.generate_content_config is not None
        assert summary.generate_content_config.thinking_config.thinking_budget == 0

        root = create_root_agent(
            system_instruction="prompt",
            model="gemini-2.5-flash",
            thinking_budget=0,
        )
        assert root.generate_content_config is not None
        assert root.generate_content_config.thinking_config.thinking_budget == 0

    def test_agents_gemini_3_thinking_level(self):
        from app.agents.root_agent import create_root_agent
        from app.agents.summary_agent import create_summary_agent

        summary = create_summary_agent(model="gemini-3.5-flash-lite", thinking_budget=0)
        assert summary.generate_content_config is not None
        assert (
            summary.generate_content_config.thinking_config.thinking_level
            == ThinkingLevel.MINIMAL
        )

        root = create_root_agent(
            system_instruction="prompt",
            model="gemini-3.5-flash-lite",
            thinking_budget=0,
        )
        assert root.generate_content_config is not None
        assert (
            root.generate_content_config.thinking_config.thinking_level
            == ThinkingLevel.MINIMAL
        )

    def test_non_gemini_and_fallback_skip_generate_content_config(self):
        assert build_thinking_config("cerebras/gpt-oss-120b", 0) is None
        assert (
            build_agent_generate_content_config(
                LiteLlm(model="cerebras/gpt-oss-120b"), thinking_budget=0
            )
            is None
        )
        fallback = FallbackModel(
            models=[
                LiteLlm(model="cerebras/gpt-oss-120b"),
                ConfiguredGemini(model="gemini-3.5-flash", thinking_budget=0),
            ]
        )
        assert (
            build_agent_generate_content_config(fallback, thinking_budget=0) is None
        )

    def test_gemini_3_positive_and_pro_thinking_levels(self):
        assert (
            build_thinking_config("gemini-3.5-flash-lite", 1024).thinking_level
            == ThinkingLevel.LOW
        )
        assert (
            build_thinking_config("gemini-3.5-flash-lite", 4096).thinking_level
            == ThinkingLevel.MEDIUM
        )
        assert (
            build_thinking_config("gemini-3.5-flash-lite", 16384).thinking_level
            == ThinkingLevel.HIGH
        )
        assert build_thinking_config("gemini-3.5-flash-lite", -1) is None

        # Non-flash Gemini 3 models fall back to LOW instead of MINIMAL
        assert (
            build_thinking_config("gemini-3-pro", 0).thinking_level
            == ThinkingLevel.LOW
        )
        assert (
            build_thinking_config("gemini-3-pro", 4096).thinking_level
            == ThinkingLevel.LOW
        )
        assert (
            build_thinking_config("gemini-3-pro", 16384).thinking_level
            == ThinkingLevel.HIGH
        )

    def test_gemini_2_5_pro_zero_budget_omitted(self):
        assert build_thinking_config("gemini-2.5-pro", 0) is None
        assert build_agent_generate_content_config("gemini-2.5-pro", 0) is None

        cfg = build_thinking_config("gemini-2.5-pro", 1024)
        assert cfg is not None
        assert cfg.thinking_budget == 1024

    def test_agents_no_budget_returns_none(self):
        assert (
            build_agent_generate_content_config(
                model="gemini-3.5-flash-lite", thinking_budget=None
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_configured_gemini_injects_thinking_config(self):
        from google.genai import types

        llm = ConfiguredGemini(model="gemini-3.5-flash", thinking_budget=0)
        fake_request = MagicMock()
        fake_request.config = types.GenerateContentConfig()

        async def fake_super(self, req, stream=False):
            yield MagicMock(req=req)

        with patch(
            "google.adk.models.google_llm.Gemini.generate_content_async",
            new=fake_super,
        ):
            results = [r async for r in llm.generate_content_async(fake_request)]

        assert len(results) == 1
        assert (
            fake_request.config.thinking_config.thinking_level == ThinkingLevel.MINIMAL
        )


# ------------------------------------------------------------------ #
# SanitizingLiteLLMClient (Cerebras reasoning_content workaround)     #
# ------------------------------------------------------------------ #


class TestSanitizingLiteLLMClient:
    @pytest.mark.asyncio
    async def test_strips_reasoning_content_for_cerebras_without_mutating_input(
        self,
    ) -> None:
        client = SanitizingLiteLLMClient()
        original_messages = [
            {"role": "system", "content": "You are Vesta."},
            {"role": "user", "content": "Weather in Kyiv?"},
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "I should call get_weather_info.",
                "tool_calls": [{"id": "call_1", "type": "function"}],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "Sunny 20C"},
        ]

        with patch(
            "google.adk.models.lite_llm.LiteLLMClient.acompletion",
            new_callable=AsyncMock,
            return_value="ok",
        ) as mock_super:
            result = await client.acompletion(
                model="cerebras/gpt-oss-120b",
                messages=original_messages,
                tools=[],
            )

        assert result == "ok"
        sent_messages = mock_super.call_args.kwargs["messages"]
        assert "reasoning_content" not in sent_messages[2]
        assert sent_messages[2]["tool_calls"] == [{"id": "call_1", "type": "function"}]
        # Original caller list/dict must not be mutated
        assert "reasoning_content" in original_messages[2]

    @pytest.mark.asyncio
    async def test_preserves_reasoning_content_for_non_cerebras_models(self) -> None:
        client = SanitizingLiteLLMClient()
        original_messages = [
            {"role": "user", "content": "Hi"},
            {
                "role": "assistant",
                "content": "Hello",
                "reasoning_content": "Internal thought",
            },
        ]

        with patch(
            "google.adk.models.lite_llm.LiteLLMClient.acompletion",
            new_callable=AsyncMock,
            return_value="ok",
        ) as mock_super:
            await client.acompletion(
                model="openrouter/deepseek/deepseek-r1",
                messages=original_messages,
                tools=[],
            )

        sent_messages = mock_super.call_args.kwargs["messages"]
        assert sent_messages[1]["reasoning_content"] == "Internal thought"

    def test_sync_completion_strips_reasoning_content_for_cerebras_prefix_and_provider(
        self,
    ) -> None:
        client = SanitizingLiteLLMClient()
        original_messages = [
            {"role": "user", "content": "Hi"},
            {
                "role": "assistant",
                "content": "Hello",
                "reasoning_content": "Internal thought",
            },
        ]

        with patch(
            "google.adk.models.lite_llm.LiteLLMClient.completion",
            return_value="ok",
        ) as mock_super:
            client.completion(
                model="cerebras/gpt-oss-120b",
                messages=original_messages,
                tools=[],
            )
            sent_by_prefix = mock_super.call_args.kwargs["messages"]
            assert "reasoning_content" not in sent_by_prefix[1]
            assert "reasoning_content" in original_messages[1]

            client.completion(
                model="gpt-oss-120b",
                messages=original_messages,
                tools=[],
                custom_llm_provider="cerebras",
            )
            sent_by_provider = mock_super.call_args.kwargs["messages"]
            assert "reasoning_content" not in sent_by_provider[1]
            assert "reasoning_content" in original_messages[1]

    def test_build_adk_model_attaches_sanitizing_client_to_litellm(self) -> None:
        model = build_adk_model(["cerebras/gpt-oss-120b"])
        assert isinstance(model, LiteLlm)
        assert isinstance(model.llm_client, SanitizingLiteLLMClient)

    @pytest.mark.asyncio
    async def test_process_chat_excludes_thought_parts_from_final_response(
        self, adk_svc
    ) -> None:
        """Internal reasoning parts (thought=True) must not leak into the final reply."""
        db = AsyncMock()

        thought_part = MagicMock()
        thought_part.text = "We need to respond to user greeting. Use HTML."
        thought_part.thought = True
        thought_part.function_call = None

        answer_part = MagicMock()
        answer_part.text = "Привіт! Чим можу допомогти?"
        answer_part.thought = False
        answer_part.function_call = None

        mock_event = MagicMock()
        mock_event.is_final_response.return_value = True
        mock_event.author = "VestaRootAgent"
        mock_event.model_version = "cerebras/gpt-oss-120b"
        mock_event.usage_metadata = None
        mock_event.content = MagicMock(parts=[thought_part, answer_part])

        mock_runner, _ = _make_runner_mock([mock_event])

        with (
            patch("app.services.adk_service.create_tools", return_value={}),
            patch("app.services.adk_service.create_root_agent") as mock_create_root,
            patch(
                "app.services.adk_service.build_personalized_prompt",
                new_callable=AsyncMock,
                return_value="prompt",
            ),
            patch("app.services.adk_service.InMemoryRunner", return_value=mock_runner),
        ):
            mock_create_root.return_value = MagicMock(
                name="VestaRootAgent", sub_agents=[]
            )
            result = await adk_svc.process_chat(
                user_text="привіт", history_records=[], user_id=1, db=db
            )

        assert result == "Привіт! Чим можу допомогти?"
