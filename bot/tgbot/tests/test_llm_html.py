"""Tests for Telegram HTML sanitization and fallback in LLM handler."""

from tgbot.handlers.llm import sanitize_telegram_html


def test_sanitize_telegram_html_converts_lists_and_headings():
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
