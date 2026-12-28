"""Tests for Telegram HTML sanitization, chunking, and plain-text fallback in LLM handler."""

from unittest.mock import AsyncMock, MagicMock

from aiogram.exceptions import TelegramBadRequest
import pytest

from tgbot.handlers.llm import (
    TELEGRAM_MAX_MESSAGE_LENGTH,
    html_to_plain_text,
    sanitize_telegram_html,
    send_llm_response,
    split_telegram_message,
)


def test_sanitize_telegram_html_converts_lists_and_headings() -> None:
    raw = (
        "<h3>Останні листи</h3>"
        "<ul>\n"
        "  <li><b>Від:</b> Alice<br/>Тема: Зустріч</li>\n"
        "  <li><b>Від:</b> Bob</li>\n"
        "</ul>"
        "<p>Якщо потрібно більше деталей — напишіть!</p>"
    )

    result = sanitize_telegram_html(raw)

    assert "<ul>" not in result
    assert "</ul>" not in result
    assert "<li>" not in result
    assert "<h3>" not in result
    assert "<br" not in result
    assert "<p>" not in result
    assert "<b>Останні листи</b>" in result
    assert "• <b>Від:</b> Alice\nТема: Зустріч" in result
    assert "• <b>Від:</b> Bob" in result
    assert "Якщо потрібно більше деталей — напишіть!" in result


def test_sanitize_telegram_html_preserves_blank_lines_in_pre_and_code() -> None:
    raw = "Intro\n\n\n\n<pre>A\n\n\nB</pre>\n\n\n<code>x\n\n\ny</code>"
    result = sanitize_telegram_html(raw)

    assert "<pre>A\n\n\nB</pre>" in result
    assert "<code>x\n\n\ny</code>" in result
    assert "Intro\n\n<pre>" in result


def test_html_to_plain_text_strips_tags_decodes_entities_and_preserves_comparisons() -> None:
    assert html_to_plain_text("x<5 and y>3") == "x<5 and y>3"
    assert html_to_plain_text("<div>Done</div> &amp;") == "Done &"


def test_split_telegram_message_respects_max_length() -> None:
    long_text = "\n\n".join(f"Paragraph {i}: " + ("a" * 500) for i in range(12))
    chunks = split_telegram_message(long_text, max_length=TELEGRAM_MAX_MESSAGE_LENGTH)

    assert len(chunks) >= 2
    assert all(len(c) <= TELEGRAM_MAX_MESSAGE_LENGTH for c in chunks)
    assert "Paragraph 0:" in chunks[0]
    assert "Paragraph 11:" in chunks[-1]


@pytest.mark.asyncio
async def test_send_llm_response_falls_back_to_stripped_plain_text_on_bad_request() -> None:
    message = MagicMock()
    message.answer = AsyncMock(
        side_effect=[
            TelegramBadRequest(method=MagicMock(), message="can't parse entities"),
            None,
        ]
    )

    await send_llm_response(message, "<div>Done</div> &amp; x<5 and y>3")

    assert message.answer.await_count == 2
    assert message.answer.await_args_list[1].args == ("Done & x<5 and y>3",)
    assert message.answer.await_args_list[1].kwargs == {"parse_mode": None}


@pytest.mark.asyncio
async def test_send_llm_response_splits_oversized_messages() -> None:
    message = MagicMock()
    message.answer = AsyncMock(return_value=None)
    oversized = "<b>Header</b>\n\n" + ("word " * 1200)

    await send_llm_response(message, oversized)

    assert message.answer.await_count >= 2
    for call in message.answer.await_args_list:
        assert len(call.args[0]) <= TELEGRAM_MAX_MESSAGE_LENGTH
        assert call.kwargs == {"parse_mode": None}
        assert "<b>" not in call.args[0]
