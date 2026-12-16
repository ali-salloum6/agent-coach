from __future__ import annotations

import asyncio
import html
import itertools
import logging
import re
import time
from io import BytesIO
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut

import attachments
import coach_tools
import config
import ledger
import llm
import memory
import memory_v2
import phases
import proposals
import review
import session_store
import strong
import library
import stt
import tts
import writer_v2
from agents.registry import get_agent

MAX_TG_LEN = 4096
# A reply is never longer than 3 Telegram messages; anything past this is a runaway model.
MAX_REPLY_CHARS = 3 * MAX_TG_LEN
TELEGRAM_TRANSIENT_ERRORS = (TimedOut, NetworkError)


def _markdown_to_telegram_html(text: str) -> str:
    """Convert common Markdown to Telegram HTML so LLM replies format correctly."""
    text = html.escape(text)
    # Bold: **text**
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    # Line-start asterisk bullets → bullet character so they don't become italic
    text = re.sub(r"^\* +", "• ", text, flags=re.MULTILINE)
    # Italic: *text* (single asterisk)
    text = re.sub(r"\*([^*]+?)\*", r"<i>\1</i>", text, flags=re.DOTALL)
    # Italic: _text_
    text = re.sub(r"_([^_]+?)_", r"<i>\1</i>", text, flags=re.DOTALL)
    # Code: `text`
    text = re.sub(r"`([^`]+?)`", r"<code>\1</code>", text, flags=re.DOTALL)
    # Headers: ### or ## or # at line start
    text = re.sub(r"^### (.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"^## (.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"^# (.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    return text


def _truncate_for_telegram(text: str, max_len: int = 350) -> str:
    text = text.strip().replace("\r", " ").replace("\n", " ")
    if len(text) <= max_len:
        return text
    return text[:max_len] + "…"


def _format_openrouter_http_error_for_telegram(
    e: httpx.HTTPStatusError,
    *,
    model: str | None,
) -> str:
    status = e.response.status_code

    hint_by_status: dict[int, str] = {
        402: "OpenRouter billing error: insufficient credits (HTTP 402).",
        401: "OpenRouter authentication failed (HTTP 401). Check `OPENROUTER_API_KEY`.",
        403: "OpenRouter request forbidden (HTTP 403). Check whether this API key has access.",
        429: "OpenRouter rate limited your request (HTTP 429). Try again in a bit or use `/cheap`.",
    }
    hint = hint_by_status.get(status, f"OpenRouter returned HTTP {status} (request failed).")

    details = ""
    try:
        data = e.response.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                details = err["message"]
            elif isinstance(data.get("message"), str):
                details = data["message"]
    except Exception:
        pass
    if not details:
        details = (e.response.text or "")

    model_label = html.escape(str(model)) if model else ""
    details_short = _truncate_for_telegram(details)

    extra = ""
    if status == 402:
        extra = "\nRun `/openrouter_balance` to check your remaining credits."

    return (
        f"{hint}{extra}\n"
        f"Model: <code>{model_label}</code>\n"
        f"Details: <code>{html.escape(details_short)}</code>"
    )


def _format_openrouter_runtime_error_for_telegram(
    exc: RuntimeError,
    *,
    model: str | None,
    after_stream_failure: bool = False,
) -> str:
    """User-facing explanation for llm.chat / chat_stream RuntimeError paths."""
    raw = str(exc).strip()
    stream_detail: str | None = None
    api_detail: str | None = None
    if raw.startswith("OpenRouter stream error: "):
        stream_detail = raw[len("OpenRouter stream error: ") :].strip()
    elif raw.startswith("OpenRouter error: "):
        api_detail = raw[len("OpenRouter error: ") :].strip()

    detail = (stream_detail or api_detail or raw).strip()
    detail_lower = detail.lower()
    raw_lower = raw.lower()

    if "missing 'choices'" in raw_lower or "unexpected format" in raw_lower:
        headline = (
            "The provider returned a response the bot could not parse (no normal "
            "<code>choices</code> field). Often this is an error payload in disguise."
        )
        hint = (
            "Try again in a moment, or switch model with <code>/model</code>. "
            "If it keeps happening, check <a href=\"https://openrouter.ai/status\">OpenRouter status</a>."
        )
    elif "internal server error" in detail_lower or any(
        x in detail_lower for x in ("502", "503", "504", "bad gateway", "gateway timeout")
    ):
        headline = (
            "The model provider (OpenRouter or the upstream host, e.g. Google) hit a "
            "<b>temporary server error</b>. Your request did not succeed on their side."
        )
        hint = (
            "Wait a minute and try again, use <code>/model</code> to pick another model, "
            "or <code>/cheap</code> for a lighter one. "
            "<a href=\"https://openrouter.ai/status\">OpenRouter status</a>"
        )
    elif "provider returned error" in detail_lower:
        headline = "The upstream provider reported an error for this request (not a bug in your message)."
        hint = (
            "Retry shortly or change model with <code>/model</code>. "
            "<a href=\"https://openrouter.ai/status\">OpenRouter status</a>"
        )
    elif "rate limit" in detail_lower or "429" in detail_lower or "too many requests" in detail_lower:
        headline = "The provider rate-limited this request."
        hint = "Wait a bit, try <code>/cheap</code>, or add your own API key on OpenRouter for higher limits."
    else:
        headline = "The model provider returned an error."
        hint = (
            "Try again, or switch model with <code>/model</code>. "
            "<a href=\"https://openrouter.ai/status\">OpenRouter status</a>"
        )

    parts = [headline, "", hint]
    if after_stream_failure:
        parts.extend(
            [
                "",
                "<i>Note:</i> streaming failed first; a non-streaming retry failed too.",
            ]
        )
    model_label = html.escape(str(model)) if model else "(unknown)"
    parts.extend(
        [
            "",
            f"Model: <code>{model_label}</code>",
            f"Provider message: <code>{html.escape(_truncate_for_telegram(detail))}</code>",
        ]
    )
    return "\n".join(parts)


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx logs every request URL at INFO, and Telegram URLs carry the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

AGENT = get_agent(config.ACTIVE_AGENT)

session: dict = {
    "model": AGENT.default_model,
    "history": [],
    "web_search": False,
    "tts": config.TTS_AUTO_READ,
}

STREAM_FLUSH_INTERVAL_SECONDS = 0.25
STREAM_FLUSH_MIN_CHARS = 24
# Draft shown while the model reasons, before any answer text arrives.
THINKING_DRAFT = "💭 Thinking…"
# Warn when the conversation (excluding the system prompt) crosses these sizes;
# long histories make the model mix up stale questions with the current one.
HISTORY_WARN_THRESHOLDS = (15, 20, 25, 30)

# Memory writes still running after a reply. /new and /start wait for them so
# the fresh conversation's memory snapshot includes the last exchange.
_memory_tasks: set[asyncio.Task] = set()
_background_tasks: set[asyncio.Task] = set()
MEMORY_WRITE_WAIT_SECONDS = 90.0
_draft_id_counter = itertools.count(start=int(time.time()))

_album_lock = asyncio.Lock()
_album_pending: dict[str, dict] = {}
_tts_lock = asyncio.Lock()


def _is_allowed_user(update: Update) -> bool:
    """True if no restriction is set, or the update is from the allowed user."""
    if not config.ALLOWED_USERNAME and config.ALLOWED_USER_ID is None:
        return True
    user = update.effective_user
    if not user:
        return False
    if config.ALLOWED_USERNAME and (user.username or "").lower() == config.ALLOWED_USERNAME.lower():
        return True
    if config.ALLOWED_USER_ID is not None and user.id == config.ALLOWED_USER_ID:
        return True
    return False


def _persist_session() -> None:
    """Write the in-memory session to disk (non-fatal on failure)."""
    try:
        session_store.save(AGENT.slug, session)
    except Exception:
        log.exception("Failed to persist session (non-fatal)")


def _reset_session(model: str | None = None) -> None:
    # Prune expired recent notes BEFORE building the prompt so the model
    # never sees stale TTL entries on a fresh conversation.
    try:
        pruned = memory.prune_recent(AGENT.slug)
        if pruned:
            log.info("Pruned %d expired recent notes on /new", pruned)
    except Exception:
        log.exception("Pruning recent notes failed (non-fatal)")
    # Drop the previous on-disk conversation, and its photos and PDFs, before
    # building a fresh one.
    session_store.clear(AGENT.slug)
    attachments.clear(AGENT.slug)
    if memory_v2.enabled():
        system_prompt = AGENT.build_system_prompt(memory_v2.stable_memory(AGENT.slug), v2=True)
    else:
        system_prompt = AGENT.build_system_prompt(memory.load(AGENT.slug))
    session["model"] = model or AGENT.default_model
    session["history"] = [{"role": "system", "content": system_prompt}]
    session["web_search"] = False
    session["tts"] = config.TTS_AUTO_READ
    _persist_session()


async def _wait_for_memory_writes(update: Update) -> None:
    """Let in-flight memory writes finish before memory is snapshotted again."""
    pending = [t for t in _memory_tasks if not t.done()]
    if not pending:
        return
    log.info("Waiting for %d memory write(s) before starting fresh", len(pending))
    try:
        await update.message.chat.send_action("typing")
    except TelegramError:
        pass
    _, still_running = await asyncio.wait(pending, timeout=MEMORY_WRITE_WAIT_SECONDS)
    if still_running:
        log.warning(
            "Starting fresh with %d memory write(s) still running", len(still_running)
        )


def _load_session_or_reset() -> None:
    """Restore the last conversation from disk, or start fresh with memory."""
    loaded = session_store.load(AGENT.slug)
    if loaded is None:
        log.info("No persisted session for %s; starting fresh", AGENT.slug)
        _reset_session()
        return
    session["model"] = loaded["model"]
    session["history"] = loaded["history"]
    session["web_search"] = loaded["web_search"]
    session["tts"] = loaded["tts"]
    log.info(
        "Restored session for %s (%d messages, model=%s)",
        AGENT.slug,
        len(session["history"]),
        session["model"],
    )


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    await _wait_for_memory_writes(update)
    _reset_session()
    name = html.escape(AGENT.name)
    model = html.escape(session["model"])
    await update.message.reply_text(
        f"Hey! I'm your <b>{name}</b>.\n\n"
        "Commands:\n"
        "/new [model|cheap|mid|max] — start a fresh conversation (cheap and mid = GPT-6 Luna; max = search on)\n"
        "/search on|off — toggle web search\n"
        "/model &lt;slug&gt; — switch LLM model\n"
        "/cheap — use GPT-6 Luna (cheaper)\n"
        "/openrouter_balance — check OpenRouter remaining credits\n"
        "/read — read the last reply aloud (/read on|off for auto-read)\n"
        + ("/review — run the weekly check-in now\n" if memory_v2.enabled() else "")
        + "\n"
        "Send <b>photos</b>, image files or <b>PDFs</b> with optional captions; albums are "
        "grouped into one message for the model, which keeps seeing them until /new. "
        "<b>Voice messages</b> are transcribed.\n\n"
        f"Current model: <code>{model}</code>",
        parse_mode="HTML",
    )


async def cmd_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    raw = " ".join(ctx.args) if ctx.args else None
    raw_lower = raw.strip().lower() if raw else None
    if raw_lower == "cheap":
        model = config.CHEAP_MODEL
        search_on = False
    elif raw_lower == "mid":
        model = config.EXTRACTION_MODEL
        search_on = False
    elif raw_lower == "max":
        model = None
        search_on = True
    else:
        model = raw
        search_on = False
    await _wait_for_memory_writes(update)
    _reset_session(model)
    if search_on:
        session["web_search"] = True
        _persist_session()
    model_esc = html.escape(session["model"])
    effort = llm.reasoning_effort(session["model"]) or "provider default"
    msg = (
        "Fresh conversation started.\n"
        f"Model: <code>{model_esc}</code>\n"
        f"Reasoning effort: <code>{html.escape(effort)}</code>"
    )
    if session["web_search"]:
        msg += "\nWeb search <b>on</b>."
    await update.message.reply_text(msg, parse_mode="HTML")


async def cmd_search(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    if not ctx.args:
        status = "on" if session["web_search"] else "off"
        await update.message.reply_text(f"Web search is <b>{status}</b>.", parse_mode="HTML")
        return
    flag = ctx.args[0].lower()
    if flag == "on":
        session["web_search"] = True
        _persist_session()
        await update.message.reply_text("Web search <b>enabled</b> for this conversation.", parse_mode="HTML")
    elif flag == "off":
        session["web_search"] = False
        _persist_session()
        await update.message.reply_text("Web search <b>disabled</b>.", parse_mode="HTML")
    else:
        await update.message.reply_text("Usage: /search on|off")


async def cmd_model(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    if not ctx.args:
        model_esc = html.escape(session["model"])
        await update.message.reply_text(
            f"Current model: <code>{model_esc}</code>",
            parse_mode="HTML",
        )
        return
    slug = ctx.args[0].strip().lower()
    if slug == "mid":
        session["model"] = config.EXTRACTION_MODEL
    elif slug == "cheap":
        session["model"] = config.CHEAP_MODEL
    elif slug == "max":
        session["model"] = config.DEFAULT_MODEL
    else:
        session["model"] = ctx.args[0]
    _persist_session()
    model_esc = html.escape(session["model"])
    await update.message.reply_text(
        f"Model switched to <code>{model_esc}</code>",
        parse_mode="HTML",
    )


async def cmd_cheap(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    session["model"] = config.CHEAP_MODEL
    _persist_session()
    model_esc = html.escape(config.CHEAP_MODEL)
    await update.message.reply_text(
        f"Switched to cheap model: <code>{model_esc}</code>",
        parse_mode="HTML",
    )


def _last_assistant_reply() -> str | None:
    for msg in reversed(session["history"]):
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content
    return None


async def _upload_tts_audio(message, wav_bytes: bytes) -> None:
    audio_file = InputFile(BytesIO(wav_bytes), filename="reply.wav")
    try:
        await message.reply_audio(audio_file, title="Reply")
    except TELEGRAM_TRANSIENT_ERRORS:
        log.warning("Telegram audio upload timed out; retrying once")
        await asyncio.sleep(1.0)
        audio_file = InputFile(BytesIO(wav_bytes), filename="reply.wav")
        await message.reply_audio(audio_file, title="Reply")


async def _send_tts_audio(
    message,
    text: str,
    *,
    status_message: bool = False,
) -> None:
    """Synthesize *text* and send WAV audio to the chat."""
    if not config.TTS_ENABLED:
        if status_message:
            await message.reply_text("Text-to-speech is disabled.")
        return

    if not tts.is_speakable(text):
        if status_message:
            await message.reply_text("Nothing speakable in the last reply.")
        return

    clean_len = len(tts.reply_to_speech_text(text))
    if clean_len > tts.MAX_TTS_CHARS:
        msg = (
            f"Last reply is too long to read aloud ({clean_len:,} chars; "
            f"max {tts.MAX_TTS_CHARS:,}). Ask for a shorter summary first."
        )
        if status_message:
            await message.reply_text(msg)
        else:
            log.warning("Auto-read skipped: %s", msg)
        return

    if _tts_lock.locked():
        if status_message:
            await message.reply_text("Already generating audio — please wait.")
        else:
            log.info("Auto-read skipped: TTS already in progress")
        return

    if status_message:
        await message.reply_text("Generating audio…")
    try:
        await message.chat.send_action("record_voice")
    except TelegramError:
        log.warning("send_chat_action record_voice failed; continuing")

    async with _tts_lock:
        try:
            wav_bytes = await asyncio.to_thread(tts.synthesize_to_wav_bytes, text)
        except ValueError as e:
            if status_message:
                await message.reply_text(str(e))
            else:
                log.warning("Auto-read synthesis skipped: %s", e)
            return
        except Exception:
            log.exception("TTS synthesis failed")
            if status_message:
                await message.reply_text("Could not generate audio. Try again later.")
            return

    try:
        await _upload_tts_audio(message, wav_bytes)
    except Exception:
        log.exception("Failed to send TTS audio")
        if status_message:
            await message.reply_text(
                "Audio was generated but failed to upload. Try again."
            )


async def _background_tts(update: Update, reply: str) -> None:
    message = update.effective_message
    if message is None:
        return
    try:
        await _send_tts_audio(message, reply, status_message=False)
    except Exception:
        log.exception("Background TTS failed (non-fatal)")


async def cmd_read(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    if not config.TTS_ENABLED:
        await update.message.reply_text("Text-to-speech is disabled.")
        return

    if ctx.args:
        flag = ctx.args[0].lower()
        if flag == "on":
            session["tts"] = True
            _persist_session()
            await update.message.reply_text("Auto-read <b>enabled</b>.", parse_mode="HTML")
            return
        if flag == "off":
            session["tts"] = False
            _persist_session()
            await update.message.reply_text("Auto-read <b>disabled</b>.", parse_mode="HTML")
            return
        if flag not in ("last",):
            await update.message.reply_text("Usage: /read · /read on|off")
            return

    reply = _last_assistant_reply()
    if not reply:
        await update.message.reply_text("Nothing to read yet — send a message first.")
        return

    await _send_tts_audio(update.message, reply, status_message=True)


async def cmd_openrouter_balance(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    await update.message.reply_text("Checking usage for your current OpenRouter API key…")

    try:
        info = await llm.get_openrouter_key_info()
        usage = info.get("usage")
        usage_daily = info.get("usage_daily")
        usage_weekly = info.get("usage_weekly")
        usage_monthly = info.get("usage_monthly")
        limit = info.get("limit")
        limit_reset = info.get("limit_reset")
        limit_remaining = info.get("limit_remaining")
        label = info.get("label")
        free_tier = info.get("is_free_tier")

        def _fmt_2(value: object) -> str:
            if isinstance(value, (int, float)):
                return f"{value:.2f}"
            return str(value)

        def _next_reset_utc(reset_cycle: object) -> str:
            if not isinstance(reset_cycle, str):
                return "unknown"
            now = datetime.now(ZoneInfo("UTC"))
            cycle = reset_cycle.strip().lower()
            if cycle == "daily":
                next_ts = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
            elif cycle == "weekly":
                days_until_monday = (7 - now.weekday()) % 7
                if days_until_monday == 0:
                    days_until_monday = 7
                next_ts = (now + timedelta(days=days_until_monday)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
            elif cycle == "monthly":
                if now.month == 12:
                    next_ts = now.replace(
                        year=now.year + 1,
                        month=1,
                        day=1,
                        hour=0,
                        minute=0,
                        second=0,
                        microsecond=0,
                    )
                else:
                    next_ts = now.replace(
                        month=now.month + 1,
                        day=1,
                        hour=0,
                        minute=0,
                        second=0,
                        microsecond=0,
                    )
            else:
                return "unknown"
            return next_ts.strftime("%Y-%m-%d %H:%M UTC")

        await update.message.reply_text(
            "OpenRouter key usage (this specific API key):\n"
            f"Key label: <code>{html.escape(str(label))}</code>\n"
            f"Usage total: <code>{html.escape(_fmt_2(usage))}</code>\n"
            f"Usage today (UTC): <code>{html.escape(_fmt_2(usage_daily))}</code>\n"
            f"Usage this week (UTC): <code>{html.escape(_fmt_2(usage_weekly))}</code>\n"
            f"Usage this month (UTC): <code>{html.escape(_fmt_2(usage_monthly))}</code>\n"
            f"Key limit: <code>{html.escape(_fmt_2(limit))}</code>\n"
            f"Limit reset cycle: <code>{html.escape(str(limit_reset))}</code>\n"
            f"Next reset (UTC): <code>{html.escape(_next_reset_utc(limit_reset))}</code>\n"
            f"Key remaining: <code>{html.escape(_fmt_2(limit_remaining))}</code>\n"
            f"Free tier key: <code>{html.escape(str(free_tier))}</code>",
            parse_mode="HTML",
        )
    except httpx.HTTPStatusError as e:
        msg = _format_openrouter_http_error_for_telegram(e, model="key-info")
        await update.message.reply_text(msg, parse_mode="HTML")
    except Exception:
        log.exception("OpenRouter key usage check failed")
        await update.message.reply_text("Failed to check OpenRouter key usage. Try again later.")


async def _download_telegram_file(bot, file_id: str, *, max_bytes: int) -> bytes:
    tg_file = await bot.get_file(file_id)
    if tg_file.file_size is not None and tg_file.file_size > max_bytes:
        raise ValueError(
            f"File too large ({tg_file.file_size} bytes; max {max_bytes // (1024 * 1024)} MB)."
        )
    buf = BytesIO()
    await tg_file.download_to_memory(buf)
    data = buf.getvalue()
    if len(data) > max_bytes:
        raise ValueError(
            f"Downloaded file too large ({len(data)} bytes; max {max_bytes // (1024 * 1024)} MB)."
        )
    return data


def _attachment_label(item: dict, index: int) -> str:
    if item.get("kind") == "pdf":
        return f"PDF {index} ({item.get('file_name') or 'document.pdf'})"
    return f"Image {index}"


def _attachment_count_text(items: list[dict]) -> str:
    pdfs = sum(1 for it in items if it.get("kind") == "pdf")
    images = len(items) - pdfs
    parts = []
    if images:
        parts.append(f"{images} image(s)")
    if pdfs:
        parts.append(f"{pdfs} PDF(s)")
    return " and ".join(parts)


def _attachment_memory_summary(ts: str, items: list[dict]) -> str:
    lines = [
        f"[Sent at {ts}]",
        f"User sent {_attachment_count_text(items)}.",
    ]
    for i, it in enumerate(items, start=1):
        c = (it.get("caption") or "").strip()
        lines.append(f"{_attachment_label(it, i)} caption: {c if c else '(none)'}")
    return "\n".join(lines)


# Draft line shown while a log tool runs.
TOOL_DRAFT_LABELS = {
    "food_days": "Checking the food log",
    "find_food": "Searching the food log",
    "metric_history": "Checking body readings",
    "lift_history": "Checking lift history",
    "events": "Checking events",
    "calculate": "Calculating",
    "strong_workouts": "Checking Strong workouts",
    "saved_files": "Checking saved files",
    "read_saved_file": "Reading a saved file",
}


def _tool_kwargs() -> dict:
    """Log tools for the reply, for agents that have them under memory v2."""
    if not (memory_v2.enabled() and AGENT.log_tools):
        return {}
    tools = list(coach_tools.SCHEMAS) + list(library.SCHEMAS)
    if AGENT.strong_tool:
        tools.append(strong.SCHEMA)

    def run_tool(name: str, arguments):
        if name == "strong_workouts" and AGENT.strong_tool:
            return strong.run_tool(AGENT.slug, arguments, ledger.today_iso())
        if name in library.TOOL_NAMES:
            return library.run(AGENT.slug, name, arguments)
        return coach_tools.run(AGENT.slug, name, arguments)

    return {"tools": tools, "run_tool": run_tool}


async def _conversation_reply(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    *,
    user_content: str | list,
    memory_user_text: str,
    stream: bool,
    web_search: bool,
    allow_fallback: bool,
    model: str | None = None,
) -> None:
    """Append user turn, call the model, send reply, schedule memory extraction."""
    chat_model = model or session["model"]
    session["history"].append({"role": "user", "content": user_content})
    if memory_v2.enabled():
        # The live block must include what the previous reply saved, and
        # two memory steps must not work from the same stale food log.
        await _wait_for_memory_writes(update)
    request_messages = _request_messages(update, memory_user_text)
    tool_kwargs = _tool_kwargs()

    await _safe_send_action(update)

    reply_parts: list[str] = []
    reasoning_parts: list[str] = []
    chat_id = update.effective_chat.id if update.effective_chat else None
    can_stream_draft = (
        stream
        and chat_id is not None
        and update.effective_chat is not None
        and update.effective_chat.type == "private"
    )
    draft_id = next(_draft_id_counter)
    loop = asyncio.get_running_loop()
    last_flush_at = loop.time()
    pending_chars = 0
    response_meta: dict = {}
    reply: str | None = None

    def failed_model() -> str:
        # Attachment turns and fallbacks use another model than the session's.
        return (response_meta.get("fallback_used") or (None, chat_model))[1]

    if stream:
        if can_stream_draft:
            can_stream_draft = await _send_draft(ctx, chat_id, draft_id, THINKING_DRAFT)
        try:
            async for kind, delta in llm.chat_stream(
                messages=request_messages,
                model=chat_model,
                web_search=web_search,
                response_meta=response_meta,
                allow_fallback=allow_fallback,
                **tool_kwargs,
            ):
                if kind == "reset":
                    # Text before a tool call ("let me check") is not the answer.
                    reply_parts.clear()
                    continue
                if kind == "tool":
                    reasoning_parts.append(f"**{TOOL_DRAFT_LABELS.get(delta, 'Checking the logs')}**\n\n")
                    pending_chars += STREAM_FLUSH_MIN_CHARS
                elif kind == "reasoning":
                    # Only shown in the draft until the answer starts; never stored.
                    if reply_parts:
                        continue
                    reasoning_parts.append(delta)
                else:
                    reply_parts.append(delta)
                    if sum(map(len, reply_parts)) >= MAX_REPLY_CHARS:
                        break
                pending_chars += len(delta)

                if not can_stream_draft:
                    continue

                now = loop.time()
                should_flush = (
                    pending_chars >= STREAM_FLUSH_MIN_CHARS
                    or (now - last_flush_at) >= STREAM_FLUSH_INTERVAL_SECONDS
                )
                if not should_flush:
                    continue

                if reply_parts:
                    partial_text = "".join(reply_parts)[:MAX_TG_LEN]
                else:
                    partial_text = _reasoning_draft_text("".join(reasoning_parts))
                if partial_text.strip():
                    can_stream_draft = await _send_draft(ctx, chat_id, draft_id, partial_text)
                pending_chars = 0
                last_flush_at = now

        except Exception as exc:
            if not reply_parts:
                log.exception("LLM stream failed, trying non-stream fallback")
                fallback_attempts = 2 if isinstance(exc, httpx.ReadError) else 1
                if fallback_attempts > 1:
                    await update.message.reply_text(
                        "Temporary network issue while contacting the model provider. Retrying once."
                    )
                response_meta.pop("fallback_used", None)
                try:
                    for attempt in range(fallback_attempts):
                        try:
                            reply = await llm.chat(
                                messages=request_messages,
                                model=chat_model,
                                web_search=web_search,
                                response_meta=response_meta,
                                allow_fallback=allow_fallback,
                                **tool_kwargs,
                            )
                            break
                        except httpx.ReadError:
                            if attempt + 1 < fallback_attempts:
                                log.warning(
                                    "LLM non-stream fallback hit ReadError; retrying once"
                                )
                                await asyncio.sleep(1.0)
                                continue
                            raise
                except httpx.HTTPStatusError as e:
                    msg = _format_openrouter_http_error_for_telegram(
                        e, model=failed_model()
                    )
                    await update.message.reply_text(msg, parse_mode="HTML")
                    session["history"].pop()
                    return
                except Exception as fallback_exc:
                    log.exception("LLM call failed")
                    if isinstance(exc, httpx.HTTPStatusError):
                        msg = _format_openrouter_http_error_for_telegram(
                            exc, model=failed_model()
                        )
                        await update.message.reply_text(msg, parse_mode="HTML")
                    elif isinstance(fallback_exc, httpx.ReadError):
                        await update.message.reply_text(
                            "Model provider connection dropped again after one retry. Please try again."
                        )
                    elif isinstance(fallback_exc, RuntimeError):
                        msg = _format_openrouter_runtime_error_for_telegram(
                            fallback_exc,
                            model=failed_model(),
                            after_stream_failure=True,
                        )
                        await update.message.reply_text(msg, parse_mode="HTML")
                    else:
                        await update.message.reply_text(
                            "Something went wrong talking to the model. Try again."
                        )
                    session["history"].pop()
                    return
            else:
                log.exception("LLM stream failed mid-response, using collected partial reply")
                reply = "".join(reply_parts)
        else:
            if can_stream_draft and pending_chars > 0 and reply_parts:
                partial_text = "".join(reply_parts)[:MAX_TG_LEN]
                if partial_text.strip():
                    await _send_draft(ctx, chat_id, draft_id, partial_text)
            reply = "".join(reply_parts)
    else:
        try:
            reply = await llm.chat(
                messages=request_messages,
                model=chat_model,
                web_search=web_search,
                response_meta=response_meta,
                allow_fallback=allow_fallback,
                **tool_kwargs,
            )
        except httpx.HTTPStatusError as e:
            msg = _format_openrouter_http_error_for_telegram(e, model=failed_model())
            await update.message.reply_text(msg, parse_mode="HTML")
            session["history"].pop()
            return
        except httpx.ReadError:
            log.exception("LLM call failed (ReadError), retrying once")
            await update.message.reply_text(
                "Temporary network issue while contacting the model provider. Retrying once."
            )
            try:
                await asyncio.sleep(1.0)
                reply = await llm.chat(
                    messages=request_messages,
                    model=chat_model,
                    web_search=web_search,
                    response_meta=response_meta,
                    allow_fallback=allow_fallback,
                    **tool_kwargs,
                )
            except httpx.ReadError:
                log.exception("LLM call failed after retry")
                await update.message.reply_text(
                    "Model provider connection dropped again after one retry. Please try again."
                )
                session["history"].pop()
                return
            except httpx.HTTPStatusError as e:
                msg = _format_openrouter_http_error_for_telegram(
                    e, model=failed_model()
                )
                await update.message.reply_text(msg, parse_mode="HTML")
                session["history"].pop()
                return
            except Exception as e:
                log.exception("LLM call failed after ReadError retry")
                if isinstance(e, RuntimeError):
                    msg = _format_openrouter_runtime_error_for_telegram(
                        e,
                        model=failed_model(),
                    )
                    await update.message.reply_text(msg, parse_mode="HTML")
                else:
                    await update.message.reply_text(
                        "Something went wrong talking to the model. Try again."
                    )
                session["history"].pop()
                return
        except RuntimeError as e:
            log.exception("LLM call failed (provider error)")
            msg = _format_openrouter_runtime_error_for_telegram(
                e,
                model=failed_model(),
            )
            await update.message.reply_text(msg, parse_mode="HTML")
            session["history"].pop()
            return
        except Exception:
            log.exception("LLM call failed")
            await update.message.reply_text(
                "Something went wrong talking to the model. Try again."
            )
            session["history"].pop()
            return

    assert reply is not None
    if len(reply) > MAX_REPLY_CHARS:
        log.warning(
            "Reply truncated from %d to %d chars; starts: %r",
            len(reply), MAX_REPLY_CHARS, reply[:200],
        )
        reply = reply[:MAX_REPLY_CHARS] + "\n\n[reply cut off: too long]"
    if not reply:
        reply = "(empty response)"
    session["history"].append({"role": "assistant", "content": reply})
    _persist_session()

    await _send_reply(update, reply)

    if fallback_info := response_meta.get("fallback_used"):
        original, fallback = fallback_info
        await update.message.reply_text(
            f"⚠️ <code>{html.escape(original)}</code> was busy or rate limited; "
            f"response was generated with <code>{html.escape(fallback)}</code>.",
            parse_mode="HTML",
        )

    memory_task = asyncio.create_task(
        _background_extract(
            memory_user_text, reply, chat_model, has_attachment=isinstance(user_content, list)
        )
    )
    _memory_tasks.add(memory_task)
    memory_task.add_done_callback(_memory_tasks.discard)

    if config.TTS_ENABLED and session["tts"]:
        asyncio.create_task(_background_tts(update, reply))

    # Each turn adds 2 messages, so check for crossing a threshold, not equality.
    msg_count = len(session["history"]) - 1
    if any(msg_count - 2 < t <= msg_count for t in HISTORY_WARN_THRESHOLDS):
        try:
            await update.message.reply_text(
                f"⚠️ This conversation has {msg_count} messages in history. "
                "Long histories make replies less reliable — consider /new."
            )
        except Exception:
            log.exception("Failed to send history-length warning (non-fatal)")


async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    user_text = update.message.text
    if not user_text:
        return
    # While /strong_login runs, its answers (e-mail, password, code) go to Strong
    # only: never to the model, the session history or memory.
    if _strong_login_step is not None:
        await _strong_login_answer(update, user_text)
        return
    # After Edit on a playbook card, the next message is the new wording.
    if _proposal_edit:
        await _proposal_edit_answer(update, user_text)
        return

    ts = config.format_local_time()
    await _conversation_reply(
        update,
        ctx,
        user_content=f"[Sent at {ts}]\n\n{user_text}",
        memory_user_text=user_text,
        stream=True,
        web_search=session["web_search"],
        allow_fallback=True,
    )


async def _media_group_flush_worker(key: str, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await asyncio.sleep(config.MEDIA_GROUP_DEBOUNCE_SEC)
    except asyncio.CancelledError:
        return
    async with _album_lock:
        state = _album_pending.pop(key, None)
    if not state:
        return
    update = state["last_update"]
    items: list[dict] = state["items"]
    try:
        await _handle_media_bundle(ctx, update, items)
    except Exception:
        log.exception("Failed to process media group")
        try:
            await update.message.reply_text(
                "Something went wrong processing your attachments. Try again or send fewer files."
            )
        except Exception:
            log.exception("Could not send media group error reply")


async def _enqueue_album_item(
    key: str,
    item: dict,
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
) -> None:
    async with _album_lock:
        if key not in _album_pending:
            _album_pending[key] = {"items": [], "task": None, "last_update": update}
        st = _album_pending[key]
        st["items"].append(item)
        st["last_update"] = update
        if st["task"] is not None:
            st["task"].cancel()
            st["task"] = None
        st["task"] = asyncio.create_task(_media_group_flush_worker(key, ctx))


async def _handle_media_bundle(
    ctx: ContextTypes.DEFAULT_TYPE,
    update: Update,
    items: list[dict],
) -> None:
    if not _is_allowed_user(update):
        return
    if len(items) > config.MAX_VISION_IMAGES:
        await update.message.reply_text(
            f"Too many attachments in one batch (max {config.MAX_VISION_IMAGES}). "
            "Send fewer files or split into multiple messages."
        )
        return

    ts = config.format_local_time()
    memory_user_text = _attachment_memory_summary(ts, items)

    content_parts: list[dict] = []
    preamble_lines = [
        f"[Sent at {ts}]",
        f"The user attached {_attachment_count_text(items)}.",
    ]
    for i, it in enumerate(items, start=1):
        cap = (it.get("caption") or "").strip()
        label = _attachment_label(it, i)
        if cap:
            preamble_lines.append(f"{label} caption: {cap}")
        else:
            preamble_lines.append(f"{label}: (no caption)")
    content_parts.append({"type": "text", "text": "\n".join(preamble_lines)})

    total_bytes = 0
    downloads: list[tuple[str, bytes, str, str | None]] = []
    for idx, it in enumerate(items, start=1):
        file_id = it["file_id"]
        is_pdf = it.get("kind") == "pdf"
        mime = "application/pdf" if is_pdf else it.get("mime_type") or "image/jpeg"
        label = _attachment_label(it, idx)
        max_bytes = config.MAX_PDF_BYTES if is_pdf else config.MAX_IMAGE_BYTES
        try:
            raw = await _download_telegram_file(
                ctx.bot,
                file_id,
                max_bytes=max_bytes,
            )
        except ValueError as e:
            log.warning("%s rejected: %s", label, e)
            await update.message.reply_text(
                f"{label} is too large or invalid: {e} "
                f"(max {max_bytes // (1024 * 1024)} MB per file)."
            )
            return
        except TelegramError:
            log.exception("Telegram file download failed for %s", label)
            await update.message.reply_text(
                f"Could not download {label} from Telegram. Try again."
            )
            return
        except Exception:
            log.exception("Unexpected error downloading %s", label)
            await update.message.reply_text(
                f"Could not download {label}. Try again."
            )
            return
        total_bytes += len(raw)
        if total_bytes > config.MAX_VISION_PAYLOAD_BYTES:
            await update.message.reply_text(
                "Combined attachment size is too large for one request. "
                "Send fewer or smaller files."
            )
            return
        downloads.append((label, raw, mime, (it.get("file_name") or "document.pdf") if is_pdf else None))

    # Saved only once every file passed the checks. The history keeps a
    # reference, so the model keeps seeing the files until /new.
    for label, raw, mime, file_name in downloads:
        content_parts.append(
            attachments.save(AGENT.slug, raw, label=label, mime_type=mime, file_name=file_name)
        )
    _keep_in_library(items, downloads)

    await _conversation_reply(
        update,
        ctx,
        user_content=content_parts,
        memory_user_text=memory_user_text,
        stream=True,
        web_search=False,
        allow_fallback=False,
        model=config.VISION_MODEL,
    )


_library_tasks: set[asyncio.Task] = set()


def _library_enabled() -> bool:
    return memory_v2.enabled() and AGENT.log_tools


def _keep_in_library(items: list[dict], downloads: list[tuple[str, bytes, str, str | None]]) -> None:
    """Keep PDFs and images sent as files for good, and read each new one into text
    in the background. Compressed photos (usually meals) are not kept."""
    if not _library_enabled():
        return
    for it, (_label, raw, mime, file_name) in zip(items, downloads):
        if it.get("kind") not in ("pdf", "document"):
            continue
        try:
            row, new = library.add(AGENT.slug, raw, mime_type=mime,
                                   file_name=file_name or it.get("file_name"), caption=it.get("caption"))
        except OSError:
            log.exception("Saving a sent file to the library failed")
            continue
        if new or not library.has_text(AGENT.slug, row):
            log.info("Saved %s to the library as %s", row["name"], row["id"])
            task = asyncio.get_running_loop().create_task(library.transcribe(AGENT.slug, row, library.read_with_model))
            _library_tasks.add(task)
            task.add_done_callback(_library_tasks.discard)


def _photo_size(sizes):
    """The largest of Telegram's copies of a photo whose long side fits
    MAX_PHOTO_SIDE (the smallest copy if none does)."""
    fitting = [p for p in sizes if max(p.width, p.height) <= config.MAX_PHOTO_SIDE]
    return max(fitting, key=lambda p: p.width * p.height) if fitting else min(
        sizes, key=lambda p: p.width * p.height
    )


def _media_item_from_message(message) -> dict | None:
    if message.photo:
        return {
            "kind": "photo",
            "file_id": _photo_size(message.photo).file_id,
            "caption": message.caption,
            "mime_type": "image/jpeg",
        }
    if message.document and message.document.mime_type:
        mime = str(message.document.mime_type)
        if mime == "application/pdf":
            return {
                "kind": "pdf",
                "file_id": message.document.file_id,
                "caption": message.caption,
                "mime_type": mime,
                "file_name": message.document.file_name or "document.pdf",
            }
        if not mime.startswith("image/"):
            return None
        return {
            "kind": "document",
            "file_id": message.document.file_id,
            "caption": message.caption,
            "mime_type": message.document.mime_type,
            "file_name": message.document.file_name,
        }
    return None


async def handle_media(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    message = update.message
    if not message:
        return
    item = _media_item_from_message(message)
    if not item:
        return

    chat = update.effective_chat
    if not chat:
        return

    mg_id = message.media_group_id
    if mg_id is None:
        await _handle_media_bundle(ctx, update, [item])
        return

    key = f"{chat.id}:{mg_id}"
    await _enqueue_album_item(key, item, update, ctx)


MAX_HEARD_ECHO_CHARS = 1000


async def handle_voice(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Transcribe a voice note, audio file or round video, then answer it like text.

    Every failure gets a reply saying what went wrong, so a voice message is
    never silently dropped.
    """
    if not _is_allowed_user(update):
        return
    message = update.message
    if not message:
        return
    media = message.voice or message.audio or message.video_note
    if media is None:
        return
    duration = getattr(media, "duration", None) or 0
    if duration > config.MAX_VOICE_SECONDS:
        await message.reply_text(
            f"That recording is {duration // 60} min long; I can transcribe up to "
            f"{config.MAX_VOICE_SECONDS // 60} min. Send a shorter one or type it."
        )
        return
    await _safe_send_action(update)
    try:
        audio = await _download_telegram_file(ctx.bot, media.file_id, max_bytes=config.MAX_VOICE_BYTES)
    except ValueError as e:
        await message.reply_text(f"That recording is too large to download: {e}")
        return
    except Exception:
        log.exception("Downloading a voice message failed")
        await message.reply_text("Couldn't download that voice message from Telegram. Send it again in a moment.")
        return
    try:
        heard = await stt.transcribe(audio, timeout=config.VOICE_TIMEOUT_SECONDS)
    except stt.NotAvailable as e:
        log.error("Voice message not transcribed: %s", e)
        await message.reply_text("Voice messages aren't working on the bot right now. Please type it for now.")
        return
    except asyncio.TimeoutError:
        log.error("Transcribing a %ss voice message timed out", duration)
        await message.reply_text("Transcribing that took too long. Send a shorter voice message or type it.")
        return
    except Exception:
        log.exception("Transcribing a voice message failed")
        await message.reply_text("Couldn't transcribe that voice message. Send it again or type it.")
        return
    text = heard.text.strip()
    if not text:
        await message.reply_text("I couldn't make out any speech in that voice message.")
        return
    log.info("Transcribed a %.0fs voice message (%s, %d chars)", heard.seconds, heard.language, len(text))
    echo = text if len(text) <= MAX_HEARD_ECHO_CHARS else text[:MAX_HEARD_ECHO_CHARS].rstrip() + "…"
    try:
        await message.reply_text(f"🎙️ {echo}")
    except TelegramError:
        log.warning("Could not echo the transcript; answering anyway")
    caption = (message.caption or "").strip()
    user_text = f"(Voice message, transcribed) {text}" + (f"\nCaption: {caption}" if caption else "")
    ts = config.format_local_time()
    await _conversation_reply(
        update,
        ctx,
        user_content=f"[Sent at {ts}]\n\n{user_text}",
        memory_user_text=user_text,
        stream=True,
        web_search=session["web_search"],
        allow_fallback=True,
    )


async def handle_unsupported(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Answer message types the bot cannot read instead of ignoring them."""
    if not _is_allowed_user(update) or not update.message:
        return
    await update.message.reply_text(
        "I can't read that kind of message. Send text, photos, PDFs or voice messages."
    )


async def _telegram_reply(
    message,
    text: str,
    *,
    parse_mode: str | None = None,
) -> None:
    """Send a Telegram message with one retry on transient network errors."""
    for attempt in range(2):
        try:
            if parse_mode:
                await message.reply_text(text, parse_mode=parse_mode)
            else:
                await message.reply_text(text)
            return
        except BadRequest:
            if parse_mode:
                await message.reply_text(text)
                return
            raise
        except TELEGRAM_TRANSIENT_ERRORS:
            if attempt == 0:
                log.warning("Telegram reply timed out; retrying once")
                await asyncio.sleep(1.0)
                continue
            raise


async def _safe_send_action(update: Update) -> None:
    try:
        await update.message.chat.send_action("typing")
    except TELEGRAM_TRANSIENT_ERRORS:
        log.warning("send_chat_action timed out; continuing without typing indicator")
    except TelegramError:
        log.exception("send_chat_action failed; continuing without typing indicator")


async def _handle_app_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled bot error", exc_info=context.error)

    if session["history"] and session["history"][-1].get("role") == "user":
        session["history"].pop()
        _persist_session()

    if not isinstance(update, Update):
        return
    message = update.effective_message
    if message is None:
        return

    err = context.error
    if isinstance(err, TELEGRAM_TRANSIENT_ERRORS):
        user_msg = "Telegram connection timed out. Please send your message again."
    elif isinstance(err, TelegramError):
        user_msg = "Something went wrong talking to Telegram. Please try again."
    else:
        user_msg = "Something went wrong. Please try again."

    try:
        await _telegram_reply(message, user_msg)
    except Exception:
        log.exception("Could not send error reply to user")


async def _send_draft(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    draft_id: int,
    text: str,
) -> bool:
    """Try Telegram native draft streaming and return whether it remains usable."""
    if not text:
        return True
    try:
        await ctx.bot.do_api_request(
            "sendMessageDraft",
            {
                "chat_id": chat_id,
                "draft_id": draft_id,
                "text": text[:MAX_TG_LEN],
            },
        )
        return True
    except Exception:
        # Keep this non-fatal: chat should still complete via final send_message.
        log.exception("sendMessageDraft failed; disabling draft streaming for this reply")
        return False


def _reasoning_draft_text(reasoning: str) -> str:
    """Thinking header plus the tail of the reasoning streamed so far."""
    # OpenAI summaries arrive as "**Heading**\n\ntext" sections with no gap between them.
    text = re.sub(r"\*\*([^*\n]+)\*\*(?=\n)", r"\n\n\1", reasoning).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    if not text:
        return THINKING_DRAFT
    budget = MAX_TG_LEN - len(THINKING_DRAFT) - 3
    if len(text) > budget:
        text = "…" + text[-(budget - 1):]
    return f"{THINKING_DRAFT}\n\n{text}"


async def _send_reply(update: Update, text: str) -> None:
    """Send text back, handling length limits and HTML parse failures."""
    chunks = [text[i : i + MAX_TG_LEN] for i in range(0, len(text), MAX_TG_LEN)]
    for chunk in chunks:
        chunk_html = _markdown_to_telegram_html(chunk)
        await _telegram_reply(update.message, chunk_html, parse_mode="HTML")


async def _background_extract(
    user_text: str, assistant_reply: str, chat_model: str, *, has_attachment: bool = False
) -> None:
    try:
        if memory_v2.enabled():
            await writer_v2.propose_and_apply(
                AGENT.slug, user_text, assistant_reply,
                writer_model=chat_model, has_attachment=has_attachment,
            )
            if _app is not None:
                await _send_proposal_cards(_app.bot)
        else:
            await memory.extract_and_save(
                AGENT.slug, user_text, assistant_reply, chat_model=chat_model
            )
    except Exception:
        log.exception("Memory extraction failed (non-fatal)")


def _request_messages(update: Update, memory_user_text: str) -> list[dict]:
    """The messages sent to the model: the history with its saved photos and
    PDFs put back in, plus the live block in v2.

    The live block goes only into this request, never into the saved
    history, so it is always current and appears once.
    """
    messages = attachments.expand(
        AGENT.slug,
        session["history"],
        max_files=config.MAX_VISION_IMAGES,
        max_bytes=config.MAX_VISION_PAYLOAD_BYTES,
    )
    if not memory_v2.enabled():
        return messages
    try:
        if update.effective_chat:
            memory_v2.remember_chat(AGENT.slug, update.effective_chat.id)
        phases.apply_due(AGENT.slug, today=ledger.today_iso())
        live = memory_v2.live_context(AGENT.slug, memory_user_text)
        return memory_v2.with_live_context(messages, live)
    except Exception:
        log.exception("Building the live memory block failed; sending without it")
        return messages


async def _send_checkin(bot, chat_id: int) -> None:
    """Run the weekly review and send its check-in to the user."""
    phases.apply_due(AGENT.slug, today=ledger.today_iso())
    result = review.run(AGENT.slug, today=ledger.today_iso())
    text = result["text"]
    try:
        await bot.send_message(chat_id, _markdown_to_telegram_html(text), parse_mode="HTML")
    except BadRequest:
        await bot.send_message(chat_id, text)
    session["history"].append({"role": "assistant", "content": text})
    _persist_session()


async def _weekly_review_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = memory_v2.chat_id(AGENT.slug)
    if chat_id is None:
        log.warning("Weekly review skipped: no chat id stored yet")
        return
    try:
        await _send_checkin(context.bot, chat_id)
        log.info("Weekly review sent")
    except Exception:
        log.exception("Weekly review failed")


async def cmd_review(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    if not memory_v2.enabled():
        await update.message.reply_text("The weekly review needs memory v2.")
        return
    await _wait_for_memory_writes(update)
    memory_v2.remember_chat(AGENT.slug, update.effective_chat.id)
    await _send_checkin(ctx.bot, update.effective_chat.id)


# ---------------------------------------------------------------------------
# Strong (strong.py): sign-in from Telegram and a status check.
# The flow keeps the e-mail and the MFA challenge in memory only; the password
# is passed straight to Strong and its message is deleted from the chat.

_strong_login_step: str | None = None  # "email", "password", "code" or None
_strong_login_state: dict = {}
STRONG_LOGIN_TIMEOUT = 15 * 60


def _strong_login_reset() -> None:
    global _strong_login_step
    _strong_login_step = None
    _strong_login_state.clear()


async def cmd_strong_login(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    global _strong_login_step
    if not _is_allowed_user(update):
        return
    _strong_login_reset()
    _strong_login_step = "email"
    _strong_login_state["started"] = time.time()
    await update.message.reply_text(
        "Connecting Strong. Send the e-mail you sign in to Strong with, or \"cancel\" to stop.\n\n"
        "Next I'll ask for your Strong password. I delete that message as soon as I've read it, "
        "send it only to Strong, and never save it."
    )


async def _strong_delete(update: Update) -> None:
    try:
        await update.message.delete()
    except TelegramError:
        log.warning("Could not delete a Strong login message", exc_info=True)


async def _strong_login_answer(update: Update, text: str) -> None:
    global _strong_login_step
    step = _strong_login_step
    if text.strip().lower() in ("cancel", "/cancel", "stop"):
        _strong_login_reset()
        await update.message.reply_text("Strong sign-in stopped.")
        return
    if time.time() - _strong_login_state.get("started", 0) > STRONG_LOGIN_TIMEOUT:
        if step == "password":
            await _strong_delete(update)
        _strong_login_reset()
        await update.message.reply_text("The Strong sign-in timed out. Send /strong_login to start again.")
        return
    try:
        if step == "email":
            _strong_login_state["email"] = text.strip()
            _strong_login_step = "password"
            await update.message.reply_text("Now send your Strong password.")
        elif step == "password":
            await _strong_delete(update)
            email = _strong_login_state.get("email", "")
            mfa = await asyncio.to_thread(strong.login, AGENT.slug, email, text)
            if mfa is None:
                await _strong_login_done(update)
            else:
                _strong_login_state["mfa"] = mfa
                _strong_login_step = "code"
                await update.message.reply_text(
                    "Password deleted from the chat. Strong has e-mailed you a 6-digit code: send it here."
                )
        elif step == "code":
            await asyncio.to_thread(strong.submit_mfa_code, AGENT.slug, _strong_login_state["mfa"], text)
            await _strong_login_done(update)
    except strong.StrongError as exc:
        log.warning("Strong sign-in failed at the %s step: %s", step, exc)
        if step == "password":
            _strong_login_reset()
            await update.message.reply_text(f"{exc} Send /strong_login to try again.")
        else:
            await update.message.reply_text(str(exc))
    except Exception:
        log.exception("Strong sign-in crashed at the %s step", step)
        _strong_login_reset()
        await update.message.reply_text("The Strong sign-in hit an error on my side. Send /strong_login to try again.")


async def _strong_login_done(update: Update) -> None:
    _strong_login_reset()
    try:
        snapshot = await asyncio.to_thread(strong.sync, AGENT.slug)
        found = await asyncio.to_thread(strong.workouts, snapshot, AGENT.slug)
        last = f", the latest on {found[-1]['date']}" if found else ""
        await update.message.reply_text(f"Strong is connected. I can see {len(found)} workouts{last}.")
    except strong.StrongError as exc:
        await update.message.reply_text(f"Strong is connected, but the first sync failed: {exc}")


async def cmd_strong_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    if not strong.connected(AGENT.slug):
        await update.message.reply_text("Strong is not connected. Send /strong_login to connect it.")
        return
    try:
        snapshot = await asyncio.to_thread(strong.sync, AGENT.slug)
        found = await asyncio.to_thread(strong.workouts, snapshot, AGENT.slug)
    except strong.StrongError as exc:
        await update.message.reply_text(str(exc))
        return
    last = f" The latest is from {found[-1]['date']}." if found else ""
    await update.message.reply_text(f"Strong is connected and synced: {len(found)} workouts.{last}")


async def cmd_strong_logout(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed_user(update):
        return
    _strong_login_reset()
    strong.disconnect(AGENT.slug)
    await update.message.reply_text("Strong is disconnected and its cached workouts are deleted.")


async def _strong_sync_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Keep the Strong copy and the lift log fresh without waiting for a question."""
    if not strong.connected(AGENT.slug):
        return
    try:
        await asyncio.to_thread(strong.ensure_fresh, AGENT.slug, strong.SYNC_MAX_AGE - 60)
    except strong.StrongError as exc:
        log.warning("Background Strong sync failed: %s", exc)
    except Exception:
        log.exception("Background Strong sync failed")


# Playbook proposals (proposals.py): each one the coach makes is sent as a card
# with Accept, Edit and Reject buttons. Only the user's press, or the wording
# they send after Edit, changes the playbook.

_app = None  # the running Application, so the memory step can send cards
_proposal_cards_lock = asyncio.Lock()
_proposal_edit: dict = {}  # {"pid", "started", "chat_id", "message_id"} while an edit waits
PROPOSAL_EDIT_TIMEOUT = 30 * 60


def _proposal_keyboard(pid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Accept", callback_data=proposals.callback_data(proposals.ACCEPT, pid)),
        InlineKeyboardButton("✏️ Edit", callback_data=proposals.callback_data(proposals.EDIT, pid)),
        InlineKeyboardButton("❌ Reject", callback_data=proposals.callback_data(proposals.REJECT, pid)),
    ]])


async def _send_proposal_cards(bot) -> int:
    """Send a card for every waiting proposal that has none yet. Returns how many were sent."""
    if not memory_v2.enabled():
        return 0
    chat_id = memory_v2.chat_id(AGENT.slug)
    if chat_id is None:
        return 0
    sent = 0
    async with _proposal_cards_lock:
        for item in proposals.unsent(AGENT.slug):
            try:
                message = await bot.send_message(
                    chat_id, proposals.card_html(item), parse_mode="HTML",
                    reply_markup=_proposal_keyboard(item["id"]),
                )
            except TelegramError:
                log.exception("Could not send the card for proposal %s", item["id"])
                break
            proposals.mark_sent(AGENT.slug, item["id"], message.message_id)
            sent += 1
    if sent:
        log.info("Sent %d playbook proposal card(s)", sent)
    return sent


async def _proposal_cards_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await _send_proposal_cards(context.bot)
    except Exception:
        log.exception("Sending playbook proposal cards failed")


async def _wait_for_memory_tasks() -> None:
    """Let a running memory step finish, so a button and the memory step never write the playbook at once."""
    running = [t for t in _memory_tasks if not t.done()]
    if running:
        await asyncio.wait(running, timeout=MEMORY_WRITE_WAIT_SECONDS)


async def _close_card(bot, chat_id: int, message_id: int | None, item: dict, status: str) -> None:
    if not message_id:
        return
    try:
        await bot.edit_message_text(
            proposals.card_html(item) + f"\n\n<b>{html.escape(status)}</b>",
            chat_id=chat_id, message_id=message_id, parse_mode="HTML", reply_markup=None,
        )
    except TelegramError:
        log.warning("Could not update the card for proposal %s", item["id"], exc_info=True)


async def handle_proposal_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if not _is_allowed_user(update):
        await query.answer()
        return
    parsed = proposals.parse_callback(query.data)
    if parsed is None:
        await query.answer()
        return
    action, pid = parsed
    chat_id = query.message.chat_id if query.message else None
    message_id = query.message.message_id if query.message else None
    if action == proposals.EDIT:
        if proposals.find(AGENT.slug, pid) is None:
            await query.answer(f"{pid} is no longer waiting.", show_alert=True)
            return
        _proposal_edit.clear()
        _proposal_edit.update(pid=pid, started=time.time(), chat_id=chat_id, message_id=message_id)
        await query.answer()
        await ctx.bot.send_message(
            chat_id, f"Send the wording you want for {pid}. It replaces the proposed text and is saved "
            "as accepted. Send \"cancel\" to keep the card open."
        )
        return
    await _wait_for_memory_tasks()
    try:
        if action == proposals.ACCEPT:
            item = proposals.accept(AGENT.slug, pid)
            status = "✅ Accepted: added to the playbook."
        else:
            item = proposals.reject(AGENT.slug, pid)
            status = "❌ Rejected."
    except proposals.ProposalError as exc:
        await query.answer(str(exc)[:190], show_alert=True)
        return
    except Exception:
        log.exception("Answering proposal %s failed", pid)
        await query.answer("Something went wrong; nothing was changed.", show_alert=True)
        return
    if _proposal_edit.get("pid") == pid:
        _proposal_edit.clear()
    await query.answer(status)
    await _close_card(ctx.bot, chat_id, message_id, item, status)


async def _proposal_edit_answer(update: Update, text: str) -> None:
    state = dict(_proposal_edit)
    _proposal_edit.clear()
    pid = state["pid"]
    if time.time() - state.get("started", 0) > PROPOSAL_EDIT_TIMEOUT:
        await update.message.reply_text(f"The edit of {pid} timed out. Press Edit on its card again.")
        return
    if text.strip().lower() == "cancel":
        await update.message.reply_text(f"Edit stopped; {pid} is still waiting.")
        return
    await _wait_for_memory_tasks()
    try:
        item = proposals.accept_edited(AGENT.slug, pid, text)
    except proposals.ProposalError as exc:
        await update.message.reply_text(f"{pid} was not saved: {exc}")
        return
    except Exception:
        log.exception("Saving the edited proposal %s failed", pid)
        await update.message.reply_text(f"Something went wrong; {pid} was not changed.")
        return
    status = "✏️ Accepted with your wording."
    await update.message.reply_text(f"Saved to the playbook:\n{' '.join(text.split())}")
    await _close_card(update.get_bot(), state.get("chat_id"), state.get("message_id"), item, status)


def _schedule_proposal_cards(application) -> None:
    """At startup, send cards for proposals that have none yet (the backlog included)."""
    if not memory_v2.enabled() or application.job_queue is None:
        return
    application.job_queue.run_once(_proposal_cards_job, when=10, name="proposal_cards")


def _schedule_strong_sync(application) -> None:
    if not AGENT.strong_tool or application.job_queue is None:
        return
    application.job_queue.run_repeating(
        _strong_sync_job, interval=strong.SYNC_MAX_AGE, first=30, name="strong_sync"
    )
    log.info("Strong sync scheduled every %d minutes", strong.SYNC_MAX_AGE // 60)


_WEEKDAYS = ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")


def _schedule_weekly_review(application) -> None:
    if not memory_v2.enabled() or application.job_queue is None:
        return
    try:
        hour, minute = (int(x) for x in config.WEEKLY_REVIEW_TIME.split(":"))
        day = _WEEKDAYS.index(config.WEEKLY_REVIEW_DAY)
        when = dtime(hour, minute, tzinfo=config.MEMORY_TIMEZONE)
    except ValueError:
        log.error(
            "Weekly review not scheduled: WEEKLY_REVIEW_DAY=%r / WEEKLY_REVIEW_TIME=%r are invalid "
            "(expected a weekday name such as monday and HH:MM)",
            config.WEEKLY_REVIEW_DAY, config.WEEKLY_REVIEW_TIME,
        )
        return
    # python-telegram-bot counts days from Sunday = 0.
    application.job_queue.run_daily(_weekly_review_job, time=when, days=(day,), name="weekly_review")
    log.info("Weekly review scheduled: %s %s", config.WEEKLY_REVIEW_DAY, config.WEEKLY_REVIEW_TIME)
    if review.is_due(AGENT.slug, today=ledger.today_iso()):
        application.job_queue.run_once(_weekly_review_job, when=60, name="weekly_review_catch_up")
        log.info("Weekly review is due from a missed run; sending it in a minute")


BOT_COMMANDS = [
    BotCommand("start", "See greeting and commands"),
    BotCommand("new", "Start fresh (cheap=cheap model, max=search on)"),
    BotCommand("search", "Toggle web search (on|off)"),
    BotCommand("model", "Switch LLM model"),
    BotCommand("cheap", "Use GPT-6 Luna (cheaper)"),
    BotCommand("read", "Read the last reply aloud"),
    BotCommand("openrouter_balance", "Check OpenRouter remaining credits"),
]
if memory_v2.enabled():
    BOT_COMMANDS.append(BotCommand("review", "Run the weekly check-in now"))
if AGENT.strong_tool:
    BOT_COMMANDS.append(BotCommand("strong_login", "Connect the Strong workout app"))
    BOT_COMMANDS.append(BotCommand("strong_status", "Check the Strong connection and sync now"))


async def _set_commands(application) -> None:
    await application.bot.set_my_commands(BOT_COMMANDS)
    # A plain task: the application is not running yet in post_init.
    for job in (stt.preload(), llm.load_model_inputs()):
        _background_tasks.add(task := asyncio.get_running_loop().create_task(job))
        task.add_done_callback(_background_tasks.discard)
    try:
        pruned = memory.prune_recent(AGENT.slug)
        if pruned:
            log.info("Pruned %d expired recent notes on startup", pruned)
    except Exception:
        log.exception("Startup prune of recent notes failed (non-fatal)")
    try:
        _load_session_or_reset()
    except Exception:
        log.exception("Session restore failed; starting fresh")
        _reset_session()


def _telegram_request() -> HTTPXRequest:
    """HTTP client for Telegram Bot API. Longer timeouts help flaky or proxied paths."""
    kwargs: dict = {
        "read_timeout": 60.0,
        "connect_timeout": 30.0,
        "write_timeout": 30.0,
        "media_write_timeout": 120.0,
    }
    if config.TELEGRAM_HTTP_PROXY:
        kwargs["proxy"] = config.TELEGRAM_HTTP_PROXY
        log.info("Telegram API client using HTTP proxy")
    return HTTPXRequest(**kwargs)


def main() -> None:
    global _app
    _app = app = (
        ApplicationBuilder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .request(_telegram_request())
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("cheap", cmd_cheap))
    app.add_handler(CommandHandler("read", cmd_read))
    app.add_handler(CommandHandler("openrouter_balance", cmd_openrouter_balance))
    app.add_handler(CommandHandler("review", cmd_review))
    if AGENT.strong_tool:
        app.add_handler(CommandHandler("strong_login", cmd_strong_login))
        app.add_handler(CommandHandler("strong_status", cmd_strong_status))
        app.add_handler(CommandHandler("strong_logout", cmd_strong_logout))
    app.add_handler(
        MessageHandler(
            (filters.PHOTO | filters.Document.IMAGE | filters.Document.PDF)
            & ~filters.COMMAND,
            handle_media,
        )
    )
    app.add_handler(CallbackQueryHandler(handle_proposal_button, pattern=rf"^{proposals.CALLBACK_PREFIX}:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(
        MessageHandler((filters.VOICE | filters.AUDIO | filters.VIDEO_NOTE) & ~filters.COMMAND, handle_voice)
    )
    # Last in the group, so it only sees new messages no handler above took.
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & ~filters.COMMAND, handle_unsupported))

    app.add_error_handler(_handle_app_error)

    app.post_init = _set_commands
    _schedule_weekly_review(app)
    _schedule_strong_sync(app)
    _schedule_proposal_cards(app)

    log.info("Bot starting with agent=%s model=%s", AGENT.name, AGENT.default_model)
    app.run_polling()


if __name__ == "__main__":
    main()
