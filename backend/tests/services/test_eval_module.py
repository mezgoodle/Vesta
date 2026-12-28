from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.eval.mock_tools import create_mock_tools
from app.eval.models import (
    EvalResult,
    EvalTestCase,
    ModelBenchmarkSummary,
    ToolCallRecord,
    calculate_cost,
)
from app.eval.runner import GeminiModelEvaluator
from app.eval.scenarios import (
    _validate_schedule_args,
    _validate_weather_args,
    get_standard_eval_scenarios,
)


def test_calculate_cost():
    """Test cost estimation for different models."""
    cost_flash_25 = calculate_cost("gemini-2.5-flash", 1_000_000, 1_000_000)
    assert cost_flash_25 == 2.80  # 0.30 + 2.50

    cost_pro_25 = calculate_cost("gemini-2.5-pro", 100_000, 100_000)
    assert cost_pro_25 == 1.125  # 0.125 + 1.000

    cost_pro_25_tiered = calculate_cost("gemini-2.5-pro", 300_000, 100_000)
    assert cost_pro_25_tiered == 2.25  # (0.3 * 2.50) + (0.1 * 15.00) = 0.75 + 1.50 = 2.25

    cost_lite = calculate_cost("gemini-3.5-flash-lite-preview", 1_000_000, 1_000_000)
    assert cost_lite == 0.375  # 0.075 + 0.30

    cost_cerebras = calculate_cost("cerebras/gpt-oss-120b", 1_000_000, 1_000_000)
    assert cost_cerebras == 1.10  # 0.35 + 0.75

    cost_groq = calculate_cost("groq/openai/gpt-oss-120b", 1_000_000, 1_000_000)
    assert cost_groq == 1.04  # 0.33 + 0.71

    cost_free = calculate_cost("openrouter/meta-llama/llama-3.3-70b:free", 500_000, 500_000)
    assert cost_free == 0.0


def test_scenario_validators():
    """Test argument validation functions."""
    assert _validate_weather_args({"city": "Kyiv"}) is True
    assert _validate_weather_args({"city": "Київ"}) is False
    assert _validate_weather_args({"city": ""}) is False

    assert (
        _validate_schedule_args(
            {"summary": "Meeting", "start_time_iso": "2026-08-25T14:30:00"}
        )
        is True
    )
    assert _validate_schedule_args({"summary": "", "start_time_iso": "2026-08-25"}) is False
    assert _validate_schedule_args({"summary": "Meeting", "start_time_iso": "invalid"}) is False


async def test_mock_tools_execution():
    """Test that all mock tools can be invoked and record calls."""
    recorded_calls = []

    def on_call(name, args):
        recorded_calls.append((name, args))

    tools = create_mock_tools(on_tool_call=on_call)
    assert len(tools) >= 10

    # Test weather mock tool (explicit city and omitted default city)
    weather_tool = next(t for t in tools if t.__name__ == "get_weather_info")
    weather_res = await weather_tool(city="Kyiv", days=3)
    assert "Current weather in Kyiv" in weather_res
    assert ("get_weather_info", {"city": "Kyiv", "days": 3}) in recorded_calls

    default_weather_res = await weather_tool(days=1)
    assert "Current weather in Kyiv" in default_weather_res
    assert ("get_weather_info", {"city": "Kyiv", "days": 1}) in recorded_calls

    # Test calendar events mock tool
    calendar_tool = next(t for t in tools if t.__name__ == "get_calendar_events")
    cal_res = await calendar_tool(days=7)
    assert "Upcoming events" in cal_res

    # Test schedule event mock tool
    sched_tool = next(t for t in tools if t.__name__ == "schedule_event_tool")
    sched_res = await sched_tool(summary="Test Sync", start_time_iso="2026-08-25T10:00:00")
    assert "successfully created" in sched_res

    # Test tasks mock tool
    task_tool = next(t for t in tools if t.__name__ == "create_task_tool")
    task_res = await task_tool(title="Buy milk")
    assert "Buy milk" in task_res


def test_standard_eval_scenarios_structure():
    """Test standard scenarios list contains expected test definitions."""
    scenarios = get_standard_eval_scenarios()
    assert len(scenarios) >= 5
    names = [s.name for s in scenarios]
    assert "direct_conversation" in names
    assert "weather_single_tool" in names
    assert "calendar_schedule_event" in names
    assert "proactive_daily_briefing" in names


async def test_evaluator_evaluate_single_test_case_mocked():
    """Test evaluator run logic with mocked Google GenAI client."""
    evaluator = GeminiModelEvaluator(api_key="test_key_fake")

    mock_part = MagicMock()
    mock_part.function_call = MagicMock()
    mock_part.function_call.name = "get_weather_info"
    mock_part.function_call.args = {"city": "Kyiv", "days": 7}

    mock_candidate = MagicMock()
    mock_candidate.content.parts = [mock_part]

    mock_response = MagicMock()
    mock_response.candidates = [mock_candidate]
    mock_response.text = "In Kyiv the weather is sunny."
    mock_response.usage_metadata.prompt_token_count = 100
    mock_response.usage_metadata.candidates_token_count = 50
    mock_response.usage_metadata.total_token_count = 150

    evaluator.client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    test_case = EvalTestCase(
        name="test_weather",
        prompt="Weather in Kyiv?",
        expected_tools=["get_weather_info"],
        tool_arg_validators={"get_weather_info": _validate_weather_args},
    )

    result = await evaluator.evaluate_single_test_case(
        model="gemini-2.5-flash", test_case=test_case
    )

    assert result.success is True
    assert result.input_tokens == 100
    assert result.output_tokens == 50
    assert len(result.tools_called) == 1
    assert result.tools_called[0].name == "get_weather_info"


async def test_evaluator_empty_candidates_safe_handling():
    """Test evaluator handles empty candidates without throwing exception."""
    evaluator = GeminiModelEvaluator(api_key="test_key_fake")

    mock_response = MagicMock()
    mock_response.candidates = []
    mock_response.text = ""
    mock_response.usage_metadata = None

    evaluator.client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    test_case = EvalTestCase(
        name="test_empty",
        prompt="Hello?",
        expected_tools=["get_weather_info"],
    )

    result = await evaluator.evaluate_single_test_case(
        model="gemini-2.5-flash", test_case=test_case
    )

    assert result.success is False
    assert any("No candidates returned" in err for err in result.validation_errors)


async def test_evaluator_direct_conversation_tool_failure():
    """Test that when expected_tools is empty, any called tool fails validation."""
    evaluator = GeminiModelEvaluator(api_key="test_key_fake")

    mock_part = MagicMock()
    mock_part.function_call = MagicMock()
    mock_part.function_call.name = "get_weather_info"
    mock_part.function_call.args = {"city": "Kyiv"}

    mock_candidate = MagicMock()
    mock_candidate.content.parts = [mock_part]

    mock_response = MagicMock()
    mock_response.candidates = [mock_candidate]
    mock_response.text = "Here is weather."
    mock_response.usage_metadata = None

    evaluator.client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    test_case = EvalTestCase(
        name="direct_conversation",
        prompt="Hi!",
        expected_tools=[],
    )

    result = await evaluator.evaluate_single_test_case(
        model="gemini-2.5-flash", test_case=test_case
    )

    assert result.success is False
    assert any("Expected no tools" in err for err in result.validation_errors)


def test_generate_markdown_report():
    """Test generating markdown report from evaluation summaries."""
    summaries = {
        "gemini-2.5-flash": ModelBenchmarkSummary(
            model="gemini-2.5-flash",
            total_tests=2,
            passed_tests=2,
            failed_tests=0,
            pass_rate_percent=100.0,
            avg_latency_seconds=0.85,
            total_tokens=500,
            total_estimated_cost_usd=0.0003,
            results=[
                EvalResult(
                    model="gemini-2.5-flash",
                    test_case_name="weather_test",
                    success=True,
                    latency_seconds=0.85,
                    input_tokens=200,
                    output_tokens=50,
                    total_tokens=250,
                    estimated_cost_usd=0.00015,
                    tools_called=[ToolCallRecord(name="get_weather_info", args={"city": "Kyiv"})],
                    response_text="Sunny in Kyiv",
                )
            ],
        )
    }

    report = GeminiModelEvaluator.generate_markdown_report(summaries)
    assert "# 📊 Gemini Models E2E Evaluation & Benchmark Report" in report
    assert "gemini-2.5-flash" in report
    assert "100.0%" in report


async def test_evaluator_litellm_model_via_adk_runner() -> None:
    """Test evaluating a LiteLLM model (e.g. Cerebras) via ADK InMemoryRunner."""
    from collections.abc import AsyncGenerator
    from typing import Any
    from unittest.mock import patch

    evaluator = GeminiModelEvaluator(api_key="test_key_fake")

    mock_session = MagicMock()
    mock_session.id = "eval-session-1"

    mock_event_text = MagicMock()
    mock_event_text.is_final_response.return_value = True
    mock_event_text.error_code = None
    mock_event_text.error_message = None
    mock_event_text.usage_metadata = MagicMock(
        prompt_token_count=150,
        candidates_token_count=40,
        total_token_count=190,
    )
    mock_part = MagicMock()
    mock_part.text = "Sunny in Kyiv, 22°C."
    mock_event_text.content = MagicMock(parts=[mock_part])

    captured: dict[str, Any] = {}

    def fake_runner_init(agent: Any, app_name: str) -> MagicMock:
        captured["agent"] = agent
        captured["app_name"] = app_name
        runner = MagicMock()
        runner.session_service = AsyncMock()
        runner.session_service.create_session = AsyncMock(return_value=mock_session)

        async def fake_run_async(**kwargs: Any) -> AsyncGenerator[MagicMock, None]:
            weather_tool = next(
                t for t in agent.tools if getattr(t, "__name__", "") == "get_weather_info"
            )
            await weather_tool(city="Kyiv", days=3)
            yield mock_event_text

        runner.run_async = fake_run_async
        return runner

    test_case = EvalTestCase(
        name="test_cerebras_weather",
        prompt="Яка погода в Києві?",
        expected_tools=["get_weather_info"],
        tool_arg_validators={"get_weather_info": _validate_weather_args},
        expected_content_keywords=["Kyiv"],
    )

    with patch("app.eval.runner.InMemoryRunner", side_effect=fake_runner_init):
        result = await evaluator.evaluate_single_test_case(
            model="cerebras/gpt-oss-120b",
            test_case=test_case,
        )

    assert result.success is True
    assert result.model == "cerebras/gpt-oss-120b"
    assert result.input_tokens == 150
    assert result.output_tokens == 40
    assert result.total_tokens == 190
    assert len(result.tools_called) == 1
    assert result.tools_called[0].name == "get_weather_info"
    assert result.tools_called[0].args == {"city": "Kyiv", "days": 3}
    assert captured["agent"].model.model == "cerebras/gpt-oss-120b"
    from app.agents.common import SanitizingLiteLLMClient

    assert isinstance(captured["agent"].model.llm_client, SanitizingLiteLLMClient)


def test_evaluator_accepts_openai_api_key_only(monkeypatch: Any) -> None:
    """Evaluator accepts and bridges OPENAI_API_KEY consistent with has_credentials_for_model."""
    import os
    from unittest.mock import patch

    for key in (
        "GOOGLE_API_KEY",
        "CEREBRAS_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    # Register cleanup for OPENAI_API_KEY before sync_provider_env_vars writes to os.environ
    monkeypatch.setenv("OPENAI_API_KEY", "")

    fake_settings = MagicMock(
        GOOGLE_API_KEY="",
        CEREBRAS_API_KEY="",
        GROQ_API_KEY="",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="sk-real-openai-key",
    )
    with patch("app.eval.runner.settings", fake_settings):
        evaluator = GeminiModelEvaluator(api_key=None)
        assert evaluator.client is None
        assert os.environ.get("OPENAI_API_KEY") == "sk-real-openai-key"

    # Default placeholder "test-key" must not be bridged into process env
    monkeypatch.setenv("OPENAI_API_KEY", "")
    from app.agents.common import sync_provider_env_vars

    fake_placeholder_settings = MagicMock(
        GOOGLE_API_KEY="",
        CEREBRAS_API_KEY="",
        GROQ_API_KEY="",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="test-key",
    )
    sync_provider_env_vars(fake_placeholder_settings)
    assert os.environ.get("OPENAI_API_KEY") == ""


async def test_evaluator_litellm_rejects_terminal_error_event() -> None:
    """Terminal error_code event fails evaluation even if expected tool already ran."""
    from collections.abc import AsyncGenerator
    from typing import Any
    from unittest.mock import patch

    evaluator = GeminiModelEvaluator(api_key="test_key_fake")
    mock_session = MagicMock(id="eval-session-err")

    mock_event_err = MagicMock()
    mock_event_err.is_final_response.return_value = True
    mock_event_err.error_code = "MAX_TOKENS"
    mock_event_err.error_message = "Truncated response"
    mock_event_err.usage_metadata = MagicMock(
        prompt_token_count=100,
        candidates_token_count=20,
        total_token_count=120,
    )
    mock_event_err.content = MagicMock(parts=[])

    def fake_runner_init(agent: Any, app_name: str) -> MagicMock:
        runner = MagicMock()
        runner.session_service = AsyncMock()
        runner.session_service.create_session = AsyncMock(return_value=mock_session)

        async def fake_run_async(**kwargs: Any) -> AsyncGenerator[MagicMock, None]:
            weather_tool = next(
                t for t in agent.tools if getattr(t, "__name__", "") == "get_weather_info"
            )
            await weather_tool(city="Kyiv", days=1)
            yield mock_event_err

        runner.run_async = fake_run_async
        return runner

    test_case = EvalTestCase(
        name="test_terminal_err",
        prompt="Weather in Kyiv?",
        expected_tools=["get_weather_info"],
    )

    with patch("app.eval.runner.InMemoryRunner", side_effect=fake_runner_init):
        result = await evaluator.evaluate_single_test_case(
            model="cerebras/gpt-oss-120b",
            test_case=test_case,
        )

    assert result.success is False
    assert result.input_tokens == 100
    assert result.output_tokens == 20
    assert result.error_message == "[MAX_TOKENS] Truncated response"
    assert any("Model Error:" in err for err in result.validation_errors)


async def test_evaluator_litellm_preserves_usage_on_mid_run_exception() -> None:
    """Tokens and estimated cost from earlier turns are preserved when a later turn raises."""
    from collections.abc import AsyncGenerator
    from typing import Any
    from unittest.mock import patch

    evaluator = GeminiModelEvaluator(api_key="test_key_fake")
    mock_session = MagicMock(id="eval-session-exc")

    mock_event_tool = MagicMock()
    mock_event_tool.is_final_response.return_value = False
    mock_event_tool.error_code = None
    mock_event_tool.error_message = None
    mock_event_tool.usage_metadata = MagicMock(
        prompt_token_count=200,
        candidates_token_count=50,
        total_token_count=250,
    )
    mock_event_tool.content = MagicMock(parts=[])

    def fake_runner_init(agent: Any, app_name: str) -> MagicMock:
        runner = MagicMock()
        runner.session_service = AsyncMock()
        runner.session_service.create_session = AsyncMock(return_value=mock_session)

        async def fake_run_async(**kwargs: Any) -> AsyncGenerator[MagicMock, None]:
            yield mock_event_tool
            raise RuntimeError("provider 503")

        runner.run_async = fake_run_async
        return runner

    test_case = EvalTestCase(
        name="test_mid_run_exc",
        prompt="Weather in Kyiv?",
        expected_tools=["get_weather_info"],
    )

    with patch("app.eval.runner.InMemoryRunner", side_effect=fake_runner_init):
        result = await evaluator.evaluate_single_test_case(
            model="cerebras/gpt-oss-120b",
            test_case=test_case,
        )

    assert result.success is False
    assert result.input_tokens == 200
    assert result.output_tokens == 50
    assert result.total_tokens == 250
    assert result.estimated_cost_usd > 0.0
    assert result.error_message == "provider 503"


