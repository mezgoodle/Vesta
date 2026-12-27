"""
Execution engine for evaluating and benchmarking multiple LLM providers.

Supports native Google Gemini models via ``google-genai`` as well as
open-source / third-party models (Cerebras, Groq, OpenRouter) via
Google ADK ``LlmAgent`` + ``LiteLlm`` + ``InMemoryRunner``.
"""

import asyncio
import datetime
import logging
import os
import time

from google import genai
from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.genai import types

from collections.abc import Callable
from typing import Any

from app.agents.common import (
    _clean_setting_str,
    build_litellm_instance,
    has_credentials_for_model,
    is_gemini_model_name,
    sync_provider_env_vars,
)
from app.core.config import settings
from app.eval.mock_tools import create_mock_tools
from app.eval.models import (
    EvalResult,
    EvalTestCase,
    ModelBenchmarkSummary,
    ToolCallRecord,
    calculate_cost,
)
from app.services.gemini_tools import build_system_instruction

logger = logging.getLogger(__name__)

_EVAL_APP_NAME = "vesta-eval"
_CREDENTIAL_PROBE_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash",
    "cerebras/gpt-oss-120b",
    "groq/openai/gpt-oss-120b",
    "openrouter/test",
    "openai/gpt-4o",
)


def _safe_int(val: object) -> int:
    """Extract an integer token count safely (ignoring bools and MagicMocks)."""
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


class GeminiModelEvaluator:
    """Evaluates and benchmarks multiple Gemini and LiteLLM models concurrently."""

    def __init__(
        self,
        api_key: str | None = None,
        max_concurrency: int = 4,
    ) -> None:
        sync_provider_env_vars(settings)

        self.api_key = (
            api_key
            or _clean_setting_str(getattr(settings, "GOOGLE_API_KEY", ""))
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
        has_any_provider_key = bool(self.api_key) or any(
            has_credentials_for_model(probe, settings)
            for probe in _CREDENTIAL_PROBE_MODELS
        )
        if not has_any_provider_key:
            raise ValueError(
                "At least one provider API key must be configured "
                "(GOOGLE_API_KEY, CEREBRAS_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY, or OPENAI_API_KEY)"
            )

        self.client = genai.Client(api_key=self.api_key) if self.api_key else None
        self.semaphore = asyncio.Semaphore(max_concurrency)

    def _build_system_instruction(self) -> str:
        return build_system_instruction()

    def _build_eval_result(
        self,
        model: str,
        test_case: EvalTestCase,
        latency: float,
        in_tokens: int,
        out_tokens: int,
        tot_tokens: int,
        tools_called: list[ToolCallRecord],
        response_text: str,
        has_response: bool = True,
        empty_error: str = "No candidates returned in response",
    ) -> EvalResult:
        """Validate tool calls and content against the test case expectations."""
        cost = calculate_cost(model, in_tokens, out_tokens)
        validation_errors: list[str] = []
        called_tool_names = [tc.name for tc in tools_called]

        if not has_response:
            validation_errors.append(empty_error)

        if not test_case.expected_tools and called_tool_names:
            validation_errors.append(
                f"Expected no tools to be called, but called: {called_tool_names}"
            )

        for expected in test_case.expected_tools:
            if expected not in called_tool_names:
                validation_errors.append(
                    f"Expected tool '{expected}' was not called (called: {called_tool_names})"
                )

        for unexpected in test_case.unexpected_tools:
            if unexpected in called_tool_names:
                validation_errors.append(
                    f"Unexpected tool '{unexpected}' was called"
                )

        for tc_record in tools_called:
            if tc_record.name in test_case.tool_arg_validators:
                validator = test_case.tool_arg_validators[tc_record.name]
                if not validator(tc_record.args):
                    validation_errors.append(
                        f"Arguments for tool '{tc_record.name}' failed validation: {tc_record.args}"
                    )

        for kw in test_case.expected_content_keywords:
            if kw.lower() not in response_text.lower():
                validation_errors.append(
                    f"Expected keyword '{kw}' missing in response"
                )

        return EvalResult(
            model=model,
            test_case_name=test_case.name,
            success=len(validation_errors) == 0,
            latency_seconds=round(latency, 3),
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            total_tokens=tot_tokens or (in_tokens + out_tokens),
            estimated_cost_usd=cost,
            tools_called=tools_called,
            response_text=response_text,
            validation_errors=validation_errors,
        )

    async def _evaluate_litellm_test_case(
        self,
        model: str,
        test_case: EvalTestCase,
        system_instruction: str,
        tools: list[Callable[..., Any]],
        tools_called: list[ToolCallRecord],
    ) -> EvalResult:
        """Run a single evaluation scenario via ADK LlmAgent + LiteLlm."""
        start_time = time.perf_counter()
        in_tokens = 0
        out_tokens = 0
        tot_tokens = 0
        response_text = ""
        saw_event = False
        terminal_error: str | None = None

        try:
            agent = LlmAgent(
                name="EvalVestaAgent",
                model=build_litellm_instance(
                    model_id=model,
                    timeout=45.0,
                    num_retries=2,
                ),
                instruction=system_instruction,
                tools=tools,
            )
            runner = InMemoryRunner(agent=agent, app_name=_EVAL_APP_NAME)
            session = await runner.session_service.create_session(
                app_name=_EVAL_APP_NAME,
                user_id="eval-user",
            )
            new_content = types.Content(
                role="user",
                parts=[types.Part(text=test_case.prompt)],
            )

            async def _run_agent() -> None:
                nonlocal in_tokens, out_tokens, tot_tokens, response_text, saw_event, terminal_error
                async for event in runner.run_async(
                    user_id="eval-user",
                    session_id=session.id,
                    new_message=new_content,
                ):
                    saw_event = True
                    usage = getattr(event, "usage_metadata", None)
                    if usage is not None:
                        p_tok = _safe_int(getattr(usage, "prompt_token_count", 0))
                        c_tok = _safe_int(getattr(usage, "candidates_token_count", 0))
                        t_tok = _safe_int(getattr(usage, "total_token_count", 0))
                        in_tokens += p_tok
                        out_tokens += c_tok
                        tot_tokens += t_tok or (p_tok + c_tok)

                    err_code = getattr(event, "error_code", None)
                    err_msg = getattr(event, "error_message", None)
                    has_err_code = (
                        isinstance(err_code, (str, int))
                        and not isinstance(err_code, bool)
                        and bool(err_code)
                    )
                    has_err_msg = isinstance(err_msg, str) and bool(err_msg.strip())
                    if has_err_code or has_err_msg:
                        code_part = f"[{err_code}] " if has_err_code else ""
                        msg_part = err_msg.strip() if has_err_msg else "Model returned an error event"
                        terminal_error = f"{code_part}{msg_part}"

                    if (
                        event.is_final_response()
                        and event.content
                        and event.content.parts
                    ):
                        text_parts = [
                            p.text
                            for p in event.content.parts
                            if hasattr(p, "text")
                            and p.text
                            and getattr(p, "thought", None) is not True
                        ]
                        if text_parts:
                            response_text = "\n".join(text_parts)

            await asyncio.wait_for(_run_agent(), timeout=60.0)
            latency = time.perf_counter() - start_time

            if terminal_error:
                resolved_total = tot_tokens or (in_tokens + out_tokens)
                return EvalResult(
                    model=model,
                    test_case_name=test_case.name,
                    success=False,
                    latency_seconds=round(latency, 3),
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                    total_tokens=resolved_total,
                    estimated_cost_usd=calculate_cost(model, in_tokens, out_tokens),
                    tools_called=tools_called,
                    response_text=response_text,
                    error_message=terminal_error,
                    validation_errors=[f"Model Error: {terminal_error}"],
                )

            return self._build_eval_result(
                model=model,
                test_case=test_case,
                latency=latency,
                in_tokens=in_tokens,
                out_tokens=out_tokens,
                tot_tokens=tot_tokens,
                tools_called=tools_called,
                response_text=response_text,
                has_response=saw_event and bool(response_text or tools_called),
                empty_error="No response events returned from ADK LiteLLM agent",
            )
        except Exception as e:
            latency = time.perf_counter() - start_time
            logger.exception("Evaluation error for model %s: %s", model, e)
            resolved_total = tot_tokens or (in_tokens + out_tokens)
            return EvalResult(
                model=model,
                test_case_name=test_case.name,
                success=False,
                latency_seconds=round(latency, 3),
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                total_tokens=resolved_total,
                estimated_cost_usd=calculate_cost(model, in_tokens, out_tokens),
                tools_called=tools_called,
                response_text=response_text,
                error_message=str(e),
                validation_errors=[f"API Exception: {str(e)}"],
            )
        finally:
            if in_tokens or out_tokens or tot_tokens:
                logger.info(
                    "Eval LLM usage",
                    extra={
                        "json_fields": {
                            "event": "eval_llm_usage",
                            "model": model,
                            "test_case": test_case.name,
                            "prompt_tokens": in_tokens,
                            "completion_tokens": out_tokens,
                            "total_tokens": tot_tokens or (in_tokens + out_tokens),
                        }
                    },
                )

    async def evaluate_single_test_case(
        self,
        model: str,
        test_case: EvalTestCase,
    ) -> EvalResult:
        """Run a single test case against a specified Gemini or LiteLLM model."""
        async with self.semaphore:
            tools_called: list[ToolCallRecord] = []

            def on_tool_call(name: str, args: dict):
                tools_called.append(ToolCallRecord(name=name, args=args))

            tools = create_mock_tools(on_tool_call=on_tool_call)
            system_instruction = (
                test_case.system_instruction_override
                or self._build_system_instruction()
            )

            if not is_gemini_model_name(model):
                return await self._evaluate_litellm_test_case(
                    model=model,
                    test_case=test_case,
                    system_instruction=system_instruction,
                    tools=tools,
                    tools_called=tools_called,
                )

            if self.client is None:
                return EvalResult(
                    model=model,
                    test_case_name=test_case.name,
                    success=False,
                    latency_seconds=0.0,
                    input_tokens=0,
                    output_tokens=0,
                    total_tokens=0,
                    estimated_cost_usd=0.0,
                    tools_called=[],
                    response_text="",
                    error_message="GOOGLE_API_KEY is required for Gemini model",
                    validation_errors=[
                        "API Exception: GOOGLE_API_KEY is required for Gemini model"
                    ],
                )

            # Configure thinking config: for Gemini 3 use thinking_level="LOW", for Gemini 2.5 use thinking_budget=0
            thinking_config = None
            if "flash" in model.lower() and hasattr(types, "ThinkingConfig"):
                try:
                    if "gemini-3" in model.lower() or "gemini-3." in model.lower():
                        thinking_config = types.ThinkingConfig(thinking_level="LOW")
                    else:
                        thinking_config = types.ThinkingConfig(thinking_budget=0)
                except Exception:
                    thinking_config = None

            config = types.GenerateContentConfig(
                system_instruction=system_instruction,
                tools=tools,
                thinking_config=thinking_config,
            )

            start_time = time.perf_counter()
            max_retries = 3
            backoff_base = 3.0
            response = None

            try:
                for attempt in range(1, max_retries + 1):
                    try:
                        # Timeout protection (60s) for models processing tools
                        response = await asyncio.wait_for(
                            self.client.aio.models.generate_content(
                                model=model,
                                contents=test_case.prompt,
                                config=config,
                            ),
                            timeout=60.0,
                        )
                        break
                    except Exception as exc:
                        err_str = str(exc)
                        is_transient = (
                            "429" in err_str
                            or "503" in err_str
                            or "RESOURCE_EXHAUSTED" in err_str
                            or "UNAVAILABLE" in err_str
                        )
                        if is_transient and attempt < max_retries:
                            await asyncio.sleep(backoff_base * attempt)
                            continue
                        raise

                latency = time.perf_counter() - start_time

                # Extract tool calls from response parts defensively only if AFC callback did not record any
                candidates = getattr(response, "candidates", None) or []
                if candidates and not tools_called:
                    content = getattr(candidates[0], "content", None)
                    parts = getattr(content, "parts", None) or []
                    for part in parts:
                        fn_call = getattr(part, "function_call", None)
                        if fn_call:
                            name = getattr(fn_call, "name", "")
                            args = getattr(fn_call, "args", {}) or {}
                            tools_called.append(
                                ToolCallRecord(name=name, args=dict(args))
                            )

                usage = getattr(response, "usage_metadata", None)
                in_tokens = _safe_int(getattr(usage, "prompt_token_count", 0)) if usage else 0
                out_tokens = (
                    _safe_int(getattr(usage, "candidates_token_count", 0)) if usage else 0
                )
                tot_tokens = _safe_int(getattr(usage, "total_token_count", 0)) if usage else 0
                response_text = getattr(response, "text", "") or ""

                return self._build_eval_result(
                    model=model,
                    test_case=test_case,
                    latency=latency,
                    in_tokens=in_tokens,
                    out_tokens=out_tokens,
                    tot_tokens=tot_tokens,
                    tools_called=tools_called,
                    response_text=response_text,
                    has_response=bool(candidates),
                    empty_error="No candidates returned in response",
                )

            except Exception as e:
                latency = time.perf_counter() - start_time
                logger.exception("Evaluation error for model %s: %s", model, e)
                return EvalResult(
                    model=model,
                    test_case_name=test_case.name,
                    success=False,
                    latency_seconds=round(latency, 3),
                    input_tokens=0,
                    output_tokens=0,
                    total_tokens=0,
                    estimated_cost_usd=0.0,
                    tools_called=[],
                    response_text="",
                    error_message=str(e),
                    validation_errors=[f"API Exception: {str(e)}"],
                )

    async def run_benchmark(
        self,
        models: list[str],
        test_cases: list[EvalTestCase],
    ) -> dict[str, ModelBenchmarkSummary]:
        """
        Run all test cases across multiple models in parallel.

        Returns:
            Dictionary mapping model name to ModelBenchmarkSummary.
        """
        tasks = []
        for model in models:
            for tc in test_cases:
                tasks.append(self.evaluate_single_test_case(model, tc))

        raw_results: list[EvalResult] = await asyncio.gather(*tasks)

        summaries: dict[str, ModelBenchmarkSummary] = {}
        for model in models:
            summaries[model] = ModelBenchmarkSummary(model=model)

        for res in raw_results:
            summary = summaries[res.model]
            summary.total_tests += 1
            if res.success:
                summary.passed_tests += 1
            else:
                summary.failed_tests += 1
            summary.total_input_tokens += res.input_tokens
            summary.total_output_tokens += res.output_tokens
            summary.total_tokens += res.total_tokens
            summary.total_estimated_cost_usd += res.estimated_cost_usd
            summary.results.append(res)

        for summary in summaries.values():
            if summary.total_tests > 0:
                summary.pass_rate_percent = round(
                    (summary.passed_tests / summary.total_tests) * 100, 1
                )
                total_latency = sum(r.latency_seconds for r in summary.results)
                summary.avg_latency_seconds = round(
                    total_latency / summary.total_tests, 2
                )
                summary.total_estimated_cost_usd = round(
                    summary.total_estimated_cost_usd, 6
                )

        return summaries

    @staticmethod
    def generate_markdown_report(
        summaries: dict[str, ModelBenchmarkSummary],
    ) -> str:
        """Generate a GitHub-flavored markdown report of benchmark results."""
        lines = [
            "# 📊 Gemini Models E2E Evaluation & Benchmark Report",
            "",
            f"**Generated:** {datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
            "",
            "## 🏆 Model Performance Summary",
            "",
            "| Model | Pass Rate | Passed / Total | Avg Latency | Total Tokens | Est. Cost ($) |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
        ]

        for s in summaries.values():
            pass_badge = "🟢" if s.pass_rate_percent == 100 else ("🟡" if s.pass_rate_percent >= 75 else "🔴")
            lines.append(
                f"| `{s.model}` | {pass_badge} {s.pass_rate_percent}% | {s.passed_tests}/{s.total_tests} | "
                f"{s.avg_latency_seconds}s | {s.total_tokens:,} | ${s.total_estimated_cost_usd:.6f} |"
            )

        lines.extend([
            "",
            "## 📋 Detailed Test Case Breakdown",
            "",
            "| Test Case | Model | Status | Latency | Tokens (In/Out) | Tools Called | Errors |",
            "| :--- | :--- | :---: | :---: | :---: | :--- | :--- |",
        ])

        for s in summaries.values():
            for r in s.results:
                status_icon = "✅ PASS" if r.success else "❌ FAIL"
                tools_str = ", ".join(f"`{t.name}`" for t in r.tools_called) or "*(none)*"
                err_str = "; ".join(r.validation_errors) if r.validation_errors else "—"
                lines.append(
                    f"| `{r.test_case_name}` | `{r.model}` | {status_icon} | {r.latency_seconds}s | "
                    f"{r.input_tokens}/{r.output_tokens} | {tools_str} | {err_str} |"
                )

        return "\n".join(lines)


ModelEvaluator = GeminiModelEvaluator
