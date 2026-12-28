import base64
from html import unescape
import logging
import re

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, Message
from aiogram.utils.markdown import hbold

from loader import dp
from tgbot.filters.approved_user import IsApprovedUserFilter
from tgbot.infrastructure.llm_service import llm_service
from tgbot.services.chat_actions import show_typing
from tgbot.services.stt import stt_service
from tgbot.states.states import ChatMessage

router = Router()
router.message.filter(IsApprovedUserFilter())
dp.include_router(router)

logger = logging.getLogger(__name__)

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
_PRE_OR_CODE_RE = re.compile(
    r"(<pre\b[^>]*>.*?</pre>|<code\b[^>]*>.*?</code>)",
    flags=re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>")


def _sanitize_non_code_segment(segment: str) -> str:
    cleaned = re.sub(r"</?(?:ul|ol)\b[^>]*>", "\n", segment, flags=re.IGNORECASE)
    cleaned = re.sub(r"<li\b[^>]*>\s*", "• ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</li>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<p\b[^>]*>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</p>", "\n\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<h[1-6]\b[^>]*>", "<b>", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</h[1-6]>", "</b>\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def sanitize_telegram_html(text: str) -> str:
    """Convert common HTML tags unsupported by Telegram into Telegram-safe HTML.

    Telegram HTML supports ``<b>``, ``<i>``, ``<u>``, ``<s>``, ``<code>``,
    ``<pre>``, ``<a>``, ``<blockquote>``, and ``<tg-spoiler>``, but rejects
    block/list tags like ``<ul>``, ``<ol>``, ``<li>``, ``<p>``, ``<br>``, and
    ``<h1>``-``<h6>`` with ``TelegramBadRequest``. Content inside ``<pre>``
    and ``<code>`` elements is preserved verbatim.
    """
    parts = _PRE_OR_CODE_RE.split(text)
    sanitized_parts = [
        part if i % 2 == 1 else _sanitize_non_code_segment(part)
        for i, part in enumerate(parts)
    ]
    return "".join(sanitized_parts).strip()


def html_to_plain_text(text: str) -> str:
    """Strip HTML tags safely (preserving comparisons like ``x<5 and y>3``) and unescape entities."""
    return unescape(_HTML_TAG_RE.sub("", text))


def split_telegram_message(
    text: str, max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH
) -> list[str]:
    """Split text into chunks that fit within Telegram's 4096-character limit."""
    if len(text) <= max_length:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_length:
        split_at = remaining.rfind("\n\n", 0, max_length)
        if split_at <= 0:
            split_at = remaining.rfind("\n", 0, max_length)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_length)
        if split_at <= 0:
            split_at = max_length

        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip("\n ")

    if remaining:
        chunks.append(remaining)
    return chunks


async def send_llm_response(message: Message, llm_response: str) -> None:
    """Send an LLM response to Telegram with HTML sanitization, chunking, and plain-text fallback."""
    formatted_response = sanitize_telegram_html(llm_response)
    if len(formatted_response) <= TELEGRAM_MAX_MESSAGE_LENGTH:
        try:
            await message.answer(formatted_response)
            return
        except TelegramBadRequest as exc:
            logger.warning(
                "Telegram rejected HTML response (%s); retrying as plain text", exc
            )

    plain_text = html_to_plain_text(formatted_response)
    for chunk in split_telegram_message(plain_text):
        await message.answer(chunk, parse_mode=None)


@router.message(Command("reset"))
async def reset_state_handler(message: Message, state: FSMContext):
    await state.clear()
    return await message.answer("State reset!")


@router.message(Command("new"))
async def new_message_command(message: Message, state: FSMContext):
    data = await state.get_data()
    if session_title := data.get("session_title"):
        await message.answer(
            f"You are in session {hbold(session_title)}. Send your message."
        )
        return await state.set_state(ChatMessage.message)
    else:
        await message.answer("Send a title for your new session.")
        return await state.set_state(ChatMessage.session_title)


@router.message(ChatMessage.session_title)
async def session_title_handler(message: Message, state: FSMContext):
    session_title = message.text
    if not session_title:
        return await message.answer("Please send a session title.")
    await state.update_data(session_title=session_title)
    await state.set_state(ChatMessage.message)
    return await message.answer("Session title set. Send your message.")


@router.message(ChatMessage.message, F.voice)
async def voice_message_handler(message: Message, state: FSMContext, user_db_id: int):
    audio_file = message.voice
    audio_bytes = await message.bot.download(audio_file)
    text = await stt_service.recognize(audio_bytes.getvalue())
    if not text:
        return await message.answer(
            "Could not recognize speech from the voice message."
        )
    return await _process_llm_request(message, state, user_db_id, text, want_voice=True)


@router.message(ChatMessage.message)
async def user_message_handler(message: Message, state: FSMContext, user_db_id: int):
    text = message.text
    if not text:
        return await message.answer("Please send a text message.")
    return await _process_llm_request(message, state, user_db_id, text)


async def _process_llm_request(
    message: Message,
    state: FSMContext,
    user_db_id: int,
    text: str,
    want_voice: bool = False,
):
    await state.update_data(message=text)
    data = await state.get_data()
    session_id = data.get("session_id")
    session_title = data.get("session_title")

    async with show_typing(message.bot, message.chat.id):
        response = await llm_service.process_prompt(
            prompt=text,
            user_id=user_db_id,
            session_id=session_id,
            session_title=session_title,
            want_voice=want_voice,
        )
    if not response:
        return await message.answer("Something went wrong")

    llm_response = response.get("response")
    if not llm_response:
        return await message.answer("Received an empty response from the assistant.")

    if audio_b64 := response.get("voice_audio"):
        voice_audio = base64.b64decode(audio_b64)
        voice = BufferedInputFile(voice_audio, filename="speech.ogg")
        await message.answer_voice(voice)

    await send_llm_response(message, llm_response)

    session_title = session_title or response.get("session_title")
    session_id = session_id or response.get("session_id")
    await state.update_data(session_title=session_title)
    await state.update_data(session_id=session_id)
    await state.set_state(ChatMessage.message)
    return await message.answer(
        "Continue typing to chat, or /chats to switch sessions, /reset to end."
    )
