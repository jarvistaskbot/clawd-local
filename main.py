import asyncio
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Optional

from telegram import Update, BotCommand
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

from config import (
    TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USERS, TELEGRAM_CHAT_ID,
    CLAUDE_CLI_PATH, CLAUDE_MODEL, OPENAI_ENABLED, OPENAI_MODEL,
    AUTO_COMPACT_THRESHOLD,
)
from memory import (
    init_db, get_or_create_session, get_history, add_message, reset_session, get_stats, clear_last_messages,
    get_active_project, set_active_project, get_or_create_project_session,
    get_or_create_project_chat_session, list_project_sessions, delete_project_session,
    reset_project_session, get_project_claude_session_id,
    log_telegram_message, search_telegram_log,
    get_thread_project, set_thread_project, list_thread_projects,
    set_brainstorm_mode, get_brainstorm_mode, clear_brainstorm_mode,
    count_project_messages,
)
from agent import handle_message, abort_current_task, set_model, get_model, MODEL_ALIASES, _task_aborted
from subagent import spawn_subagent, list_subagents, kill_subagent, cleanup_done_subagents

# Slash-command menu shown in the Telegram client (registered via set_my_commands on startup)
BOT_COMMANDS = [
    BotCommand("brainstorm", "Design-before-code mode (off to end)"),
    BotCommand("session", "Switch to a project session"),
    BotCommand("sessions", "List all project sessions"),
    BotCommand("new", "Start a new session (history preserved)"),
    BotCommand("reset", "Start a fresh conversation"),
    BotCommand("clear", "Remove last N messages from context"),
    BotCommand("compact", "Summarize history to save context"),
    BotCommand("history", "Show recent messages"),
    BotCommand("search", "Search past messages"),
    BotCommand("models", "List available Claude models"),
    BotCommand("model", "Switch Claude model"),
    BotCommand("stats", "Show session statistics"),
    BotCommand("status", "System health status"),
    BotCommand("agents", "List running subagents"),
    BotCommand("thread", "Tag this thread to a project"),
    BotCommand("kill", "Abort the current task"),
    BotCommand("restart", "Restart the bot"),
    BotCommand("stop", "Shut down the bot"),
    BotCommand("start", "Bot status and diagnostics"),
    BotCommand("help", "Show help"),
]


async def handle_message_direct(user_id: int, message: str) -> dict:
    """Handle message skipping OpenAI optimization — used for media (images, voice, video)."""
    return await handle_message(user_id, message, skip_optimize=True)


async def run_with_typing(bot, chat_id: int, coro):
    """Run a coroutine while keeping the Telegram typing indicator alive every 4s."""
    stop_typing = asyncio.Event()

    async def keep_typing():
        while not stop_typing.is_set():
            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:
                pass
            try:
                await asyncio.wait_for(asyncio.shield(stop_typing.wait()), timeout=4.0)
            except asyncio.TimeoutError:
                pass

    typing_task = asyncio.create_task(keep_typing())
    try:
        return await coro
    finally:
        stop_typing.set()
        typing_task.cancel()
from context import get_context, MEMORY_DIR, CONTEXT_FILES
from queue_manager import queue_manager, QueueFullError
from watchdog import run_watchdog, check_claude_health, is_healthy, setup_log_rotation
from media_handler import (
    download_telegram_file, process_image, transcribe_audio,
    extract_video_frame, process_video, cleanup_temp_file, is_text_file, is_image_file,
    read_text_file, is_inbox_file, save_inbox_file,
    extract_video_url, download_video_from_url,
    is_spreadsheet_file, is_presentation_file, read_xlsx, read_pptx,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

_last_activity: Optional[str] = None
_start_time: Optional[datetime] = None
bot_instance = None  # Set at startup for subagent notifications


def is_allowed(user_id: int) -> bool:
    if not TELEGRAM_ALLOWED_USERS:
        return True
    return user_id in TELEGRAM_ALLOWED_USERS


def split_message(text: str, max_len: int = 4096):
    if not text:
        return []
    if len(text) <= max_len:
        return [text]
    chunks = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        split_at = text.rfind("\n", 0, max_len)
        if split_at == -1:
            split_at = max_len
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")
    return chunks


def _escape_mentions(text: str) -> str:
    """Escape underscores inside @mentions so Telegram Markdown doesn't eat them."""
    return re.sub(r'@(\w+)', lambda m: '@' + m.group(1).replace('_', r'\_'), text)


async def safe_reply(message, text: str):
    """Send with Markdown, fall back to plain text if parsing fails."""
    try:
        await message.reply_text(_escape_mentions(text), parse_mode="Markdown")
    except Exception:
        plain = re.sub(r'[*_`\[\]()]', '', text)
        await message.reply_text(plain)


def _unpack_result(result) -> tuple:
    """Unpack agent result into (text, file_path, spawn_task). Handles both dict and str."""
    if isinstance(result, dict):
        return result.get("text", ""), result.get("file"), result.get("spawn_task")
    return result, None, None


async def _send_file_if_requested(context, chat_id: int, file_to_send: str):
    """Send a file via Telegram if the agent included a [SEND_FILE:] marker."""
    if not file_to_send:
        return
    file_path = os.path.expanduser(file_to_send)
    if os.path.exists(file_path):
        try:
            with open(file_path, "rb") as f:
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    filename=os.path.basename(file_path),
                )
        except Exception as e:
            from telegram import Bot
            await context.bot.send_message(chat_id=chat_id, text=f"Failed to send file: {e}")
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"Claude tried to send a file but it was not found: {file_path}",
        )


async def _subagent_notify(user_id: int, agent_id: str, result: str, success: bool):
    """Called when a subagent finishes — sends result to Telegram and saves to session history."""
    status = "completed" if success else "failed"
    history_entry = f"[Subagent {agent_id} {status}]\n{result}"
    try:
        project_name = get_active_project(user_id)
        session_id = get_or_create_project_chat_session(user_id, project_name)
        add_message(session_id, "assistant", history_entry)
    except Exception as e:
        logger.error("Failed to save subagent result to history: %s", e)

    if not bot_instance:
        logger.error("Cannot notify subagent result: bot_instance not set")
        return
    emoji = "✅" if success else "❌"
    header = f"{emoji} Subagent {agent_id} finished\n\n"
    for chunk in split_message(header + result):
        try:
            await bot_instance.send_message(chat_id=user_id, text=chunk)
        except Exception as e:
            logger.error("Failed to notify subagent result: %s", e)


async def _handle_spawn(user_id: int, chat_id: int, spawn_task: str):
    """Spawn a subagent and notify the user."""
    if not spawn_task:
        return
    try:
        agent_id = await spawn_subagent(user_id, spawn_task, _subagent_notify)
    except RuntimeError as e:
        if bot_instance:
            await bot_instance.send_message(chat_id=chat_id, text=f"⚠️ Cannot spawn subagent: {e}")
        return
    if bot_instance:
        try:
            await bot_instance.send_message(
                chat_id=chat_id,
                text=f"🤖 Subagent spawned (id: {agent_id})\nRunning: {spawn_task[:80]}...",
            )
        except Exception as e:
            logger.error("Failed to send spawn notification: %s", e)


def _check_claude_cli() -> str:
    try:
        result = subprocess.run(
            [CLAUDE_CLI_PATH, "--version"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return f"available ({result.stdout.strip()})"
    except Exception:
        pass
    return "unavailable"


def _get_message_thread_id(message) -> Optional[int]:
    """Return thread_id for this message: forum thread ID or None."""
    return getattr(message, "message_thread_id", None)


def _resolve_thread_project(user_id: int, chat_id: int, thread_id: Optional[int]) -> Optional[str]:
    """If this message is in a known thread, return the mapped project name."""
    if thread_id is None:
        return None
    return get_thread_project(chat_id, thread_id)


async def safe_reply_in_thread(message, text: str, thread_id: Optional[int] = None):
    """Reply to message. In forum threads, sends to same thread. Falls back to plain text."""
    kwargs = {}
    if thread_id is not None:
        kwargs["message_thread_id"] = thread_id
    try:
        await message.reply_text(_escape_mentions(text), parse_mode="Markdown", **kwargs)
    except Exception:
        plain = re.sub(r'[*_`\[\]()]', '', text)
        try:
            await message.reply_text(plain, **kwargs)
        except Exception:
            await message.reply_text(plain)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    project_name = get_active_project(user_id)
    session_id = get_or_create_project_chat_session(user_id, project_name)
    history = get_history(session_id)
    cli_status = _check_claude_cli()
    last = _last_activity or "no activity yet"
    await update.effective_message.reply_text(
        "clawd-local status\n\n"
        f"Bot running: OK\n"
        f"Claude CLI: {cli_status}\n"
        f"Project: {project_name}\n"
        f"Memory: {len(history)} messages in current session\n"
        f"Last activity: {last}\n\n"
        "Commands:\n"
        "/start - Bot status\n"
        "/session <name> - Switch project\n"
        "/sessions - List projects\n"
        "/models - List available models\n"
        "/reset - Start a fresh conversation\n"
        "/history - Show recent messages\n"
        "/stats - Show session statistics\n"
        "/status - System health status\n"
        "/upload <path> - Send a local file\n"
        "/stop - Shut down the bot\n"
        "/restart - Restart the bot\n"
        "/help - Show this help"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    await update.effective_message.reply_text(
        "Available commands:\n\n"
        "/start - Bot status and diagnostics\n"
        "/session <name> - Switch to project session\n"
        "/sessions - List all project sessions\n"
        "/session delete <name> - Delete a project session\n"
        "/models - List available Claude models\n"
        "/new - Start new session (history preserved)\n"
        "/reset - Start a fresh conversation\n"
        "/clear [N] - Remove last N messages from context (default 5)\n"
        "/brainstorm <topic> - Design-before-code mode (/brainstorm off to end)\n"
        "/compact - Summarize history to save context\n"
        "/history - Show recent messages\n"
        "/stats - Show session statistics\n"
        "/status - System health status\n"
        "/stop - Shut down the bot\n"
        "/restart - Restart the bot\n"
        "/upload <path> - Send a local file to Telegram\n"
        "/agents - List running subagents\n"
        "/agents kill <id> - Kill a subagent\n"
        "/thread set <project> - Tag this thread to a project\n"
        "/thread list - List thread→project mappings\n"
        "/search <keyword> - Search past messages\n"
        "/help - Show this help\n\n"
        "Send any text message to chat with Claude."
    )


async def models_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    current = get_model()
    lines = ["Available models:\n"]
    for alias, model_id in MODEL_ALIASES.items():
        marker = " ✅ (current)" if model_id == current else ""
        lines.append(f"  /model {alias} — {model_id}{marker}")
    await update.effective_message.reply_text("\n".join(lines))


async def model_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    args = context.args
    if not args:
        current = get_model()
        alias = next((a for a, m in MODEL_ALIASES.items() if m == current), current)
        await update.effective_message.reply_text(f"Current model: {alias} ({current})\nUsage: /model fable|opus|opus47|sonnet|haiku")
        return
    try:
        resolved = set_model(args[0])
        alias = args[0].lower()
        await update.effective_message.reply_text(f"Model set to: {alias} ({resolved})")
    except ValueError as e:
        await update.effective_message.reply_text(str(e))


async def kill_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Immediately abort any in-flight Claude task, drain the queue, and kill all subagents.
    Runs with block=False and uses executor to bypass event loop blocking.
    """
    if not is_allowed(update.effective_user.id):
        return
    import signal
    import subprocess as sp

    # Send ack immediately — don't wait
    asyncio.create_task(update.effective_message.reply_text("🔴 Killing..."))

    # 0. Run the kill in a thread so it's not blocked by the event loop
    def _do_kill():
        import subprocess as _sp
        bot_pid = os.getpid()
        _sp.run(
            f'pgrep -f "claude" | grep -v {bot_pid} | xargs kill -9 2>/dev/null',
            shell=True
        )
    loop = asyncio.get_event_loop()
    loop.run_in_executor(None, _do_kill)

    # 1. Abort the active Claude subprocess and flag the result to be discarded
    abort_current_task()

    # 2. Drain the pending queue so no queued messages start running.
    # drain() resolves the queued futures so their handlers unblock (otherwise
    # the typing indicator for those messages spins forever).
    drained = queue_manager.drain()

    # 3. Fallback: broad pgrep kill for any lingering Claude processes (NOT subagents)
    bot_pid = os.getpid()
    sp.run(
        f'pgrep -f "claude --print" | grep -v {bot_pid} | xargs kill -9 2>/dev/null',
        shell=True
    )

    parts = ["✅ Killed. Bot is ready."]
    if drained:
        parts.append(f"{drained} queued task(s) discarded.")
    await update.effective_message.reply_text(" ".join(parts))


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    await update.effective_message.reply_text("Shutting down...")
    logger.info("Stop command received. Exiting.")
    os._exit(0)


async def restart_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    await update.effective_message.reply_text("Restarting...")
    logger.info("Restart command received. Re-executing process.")
    os.execv(sys.executable, [sys.executable] + sys.argv)


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    project_name = get_active_project(user_id)
    reset_project_session(user_id, project_name)
    clear_brainstorm_mode(user_id, project_name)
    await update.effective_message.reply_text(f"Conversation reset for project '{project_name}'. Starting fresh!")


async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    project_name = get_active_project(user_id)
    reset_project_session(user_id, project_name)
    clear_brainstorm_mode(user_id, project_name)
    await update.effective_message.reply_text(
        f"🆕 New session started for project '{project_name}'. Previous history preserved but not active."
    )


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    count = 5
    if context.args:
        try:
            count = int(context.args[0])
        except ValueError:
            await update.effective_message.reply_text("Usage: /clear [N] — N must be a number.")
            return
    project_name = get_active_project(user_id)
    session_id = get_or_create_project_chat_session(user_id, project_name)
    deleted = clear_last_messages(session_id, count)
    await update.effective_message.reply_text(f"🗑 Cleared last {deleted} messages from project '{project_name}'.")


async def brainstorm_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/brainstorm <topic> — enter structured design-before-code mode (obra/superpowers
    brainstorming skill). /brainstorm off ends it. No args shows status.
    """
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    project_name = get_active_project(user_id)
    args = context.args or []

    # Toggle off
    if args and args[0].lower() in ("off", "stop", "end", "done"):
        clear_brainstorm_mode(user_id, project_name)
        await update.effective_message.reply_text(
            f"🧠 Brainstorm mode OFF for project '{project_name}'. Back to normal chat."
        )
        return

    # No args → show status / usage
    if not args:
        state = get_brainstorm_mode(user_id, project_name)
        if state and state["active"]:
            topic = state["topic"] or "(no topic set)"
            await update.effective_message.reply_text(
                f"🧠 Brainstorm mode is ON for '{project_name}'.\nTopic: {topic}\n\n"
                "Send /brainstorm off to end it."
            )
        else:
            await update.effective_message.reply_text(
                "🧠 Brainstorm mode — structured design-before-code (diverge → converge).\n\n"
                "Usage:\n"
                "  /brainstorm <topic> — start a session on that topic\n"
                "  /brainstorm off — end the session\n\n"
                "While on, I explore context, ask one question at a time, propose 2-3 "
                "approaches, and present a design for your approval before any implementation."
            )
        return

    # Start / update topic
    topic = " ".join(args).strip()
    set_brainstorm_mode(user_id, project_name, active=True, topic=topic)
    await update.effective_message.reply_text(
        f"🧠 Brainstorm mode ON for '{project_name}'.\nTopic: {topic}\n\n"
        "I'll explore context and ask my first question. No code until we've agreed a design. "
        "Send /brainstorm off anytime to stop.\n\n"
        "Type your first message (or just say 'go') to begin."
    )


async def compact_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Summarize conversation history into a compact form to save context space."""
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    project_name = get_active_project(user_id)
    session_id = get_or_create_project_chat_session(user_id, project_name)
    from memory import get_history_with_ids, delete_messages_by_ids
    messages = get_history_with_ids(session_id, limit=50)

    if len(messages) < 4:
        await update.effective_message.reply_text("Not enough history to compact (need at least 4 messages).")
        return

    await update.effective_message.reply_text(f"🗜 Compacting {len(messages)} messages...")

    # Build conversation text for summarization
    conv_text = "\n".join(
        f"{m['role'].upper()}: {m['content'][:500]}" for m in messages
    )
    summary_prompt = (
        f"Summarize this conversation history concisely in bullet points. "
        f"Preserve all important decisions, facts, code changes, and context. "
        f"Be thorough but compact.\n\n{conv_text}"
    )

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
        loop = asyncio.get_event_loop()
        from agent import call_claude
        result = await loop.run_in_executor(None, call_claude, summary_prompt, 1200)
        summary = result.get("response", "") if isinstance(result, dict) else str(result)

        # Delete exactly the summarized messages — anything that arrived while
        # Claude was summarizing stays in history untouched.
        delete_messages_by_ids([m["id"] for m in messages])
        add_message(session_id, "assistant",
            f"[COMPACTED CONTEXT — {len(messages)} messages summarized]\n\n{summary}")

        await update.effective_message.reply_text(
            f"✅ Compacted {len(messages)} messages into summary.\n\n"
            f"**Summary:**\n{summary[:2000]}"
        )
    except Exception as e:
        await update.effective_message.reply_text(f"Compact failed: {e}")


# Prevent concurrent/loop auto-compacts
_compact_in_progress = set()

async def _run_compact_silent(session_id, msg_count, bot, chat_id):
    """Auto-compact: notify -> summarize -> clear -> store."""
    if session_id in _compact_in_progress:
        logger.info("Auto-compact already running for session %s, skipping", session_id)
        return
    _compact_in_progress.add(session_id)
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=f"\U0001f5c4 Auto-compacting {msg_count} messages \u2014 hold off a moment...",
        )
        from memory import get_history_with_ids, delete_messages_by_ids
        messages = get_history_with_ids(session_id, limit=50)
        if len(messages) < 4:
            return
        conv_text = "\n".join(
            f"{m['role'].upper()}: {m['content'][:500]}" for m in messages
        )
        summary_prompt = (
            "Summarize this conversation history concisely in bullet points. "
            "Preserve all important decisions, facts, code changes, and context. "
            f"Be thorough but compact.\n\n{conv_text}"
        )
        loop = asyncio.get_event_loop()
        from agent import call_claude
        result = await loop.run_in_executor(None, call_claude, summary_prompt, 120)
        summary = result.get("response", "") if isinstance(result, dict) else str(result)
        if not summary or "exited with code" in summary or "timed out" in summary:
            logger.error("Auto-compact aborted - Claude error: %s", (summary or "")[:100])
            await bot.send_message(chat_id=chat_id, text="\u26a0\ufe0f Auto-compact skipped (Claude error) \u2014 history unchanged.")
            return
        # Delete exactly the summarized messages \u2014 new ones that arrived during
        # summarization stay in history untouched.
        delete_messages_by_ids([m["id"] for m in messages])
        add_message(session_id, "assistant",
            f"[COMPACTED CONTEXT \u2014 {len(messages)} messages summarized]\n\n{summary}")
        await bot.send_message(
            chat_id=chat_id,
            text=f"\u2705 Done \u2014 {len(messages)} messages compacted, context is fresh.",
        )
    except Exception as e:
        logger.error("Auto-compact failed: %s", e)
    finally:
        _compact_in_progress.discard(session_id)


async def _maybe_auto_compact(user_id, chat_id, bot):
    """Check session message count and trigger auto-compact if threshold is reached."""
    if AUTO_COMPACT_THRESHOLD <= 0:
        return
    project_name = get_active_project(user_id)
    session_id = get_or_create_project_chat_session(user_id, project_name)
    if session_id in _compact_in_progress:
        return
    count = count_project_messages(user_id, project_name)
    if count >= AUTO_COMPACT_THRESHOLD:
        await _run_compact_silent(session_id, count, bot, chat_id)

async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    project_name = get_active_project(user_id)
    session_id = get_or_create_project_chat_session(user_id, project_name)
    messages = get_history(session_id, limit=10)
    if not messages:
        await update.effective_message.reply_text(f"No messages in project '{project_name}' yet.")
        return
    lines = [f"📁 Project: {project_name}\n"]
    for msg in messages:
        prefix = "You" if msg["role"] == "user" else "Claude"
        content = msg["content"][:200]
        if len(msg["content"]) > 200:
            content += "..."
        lines.append(f"**{prefix}:** {content}")
    await update.effective_message.reply_text("\n\n".join(lines))


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    project_name = get_active_project(user_id)
    session_id = get_or_create_project_chat_session(user_id, project_name)
    messages = get_history(session_id, limit=9999)
    claude_sid = get_project_claude_session_id(user_id, project_name)
    s = get_stats(user_id)
    await update.effective_message.reply_text(
        f"📁 Project: {project_name}\n"
        f"Messages in project: {len(messages)}\n"
        f"Claude session: {'active' if claude_sid else 'none'}\n\n"
        f"All projects — Sessions: {s['session_count']}\n"
        f"All projects — Total messages: {s['total_messages']}"
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return

    claude_status = "✅ Healthy" if is_healthy() else "❌ Unhealthy"
    openai_status = f"✅ Enabled ({OPENAI_MODEL})" if OPENAI_ENABLED else "❌ Disabled"
    pending = queue_manager.pending_count

    uptime_str = "unknown"
    if _start_time:
        delta = datetime.now(timezone.utc) - _start_time
        hours, remainder = divmod(int(delta.total_seconds()), 3600)
        minutes = remainder // 60
        uptime_str = f"{hours}h {minutes}m"

    await update.effective_message.reply_text(
        "System Status\n\n"
        f"Bot: ✅ Running\n"
        f"Claude CLI: {claude_status}\n"
        f"OpenAI: {openai_status}\n"
        f"Queue: {pending} items pending\n"
        f"Uptime: {uptime_str}"
    )


async def _run_with_progress(update, context, coro):
    """Run a coroutine with typing indicator and progress updates for long tasks."""
    stop_typing = asyncio.Event()
    progress_msg = None
    start = time.time()

    async def keep_typing_and_progress():
        nonlocal progress_msg
        intervals = [30, 60, 120, 180, 240]
        next_idx = 0
        while not stop_typing.is_set():
            try:
                await context.bot.send_chat_action(
                    chat_id=update.effective_chat.id, action=ChatAction.TYPING)
            except Exception:
                pass
            # Check if we should show/update progress
            elapsed = time.time() - start
            next_threshold = intervals[next_idx] if next_idx < len(intervals) else intervals[-1] + (next_idx - len(intervals) + 1) * 60
            if elapsed >= next_threshold:
                next_idx += 1
                elapsed_int = int(elapsed)
                label = f"{elapsed_int // 60}min" if elapsed_int >= 120 else f"{elapsed_int}s"
                try:
                    if progress_msg is None:
                        progress_msg = await update.effective_message.reply_text(f"⏳ Still working... ({label})")
                    else:
                        await progress_msg.edit_text(f"⏳ Still working... ({label})")
                except Exception:
                    pass
            try:
                await asyncio.wait_for(asyncio.shield(stop_typing.wait()), timeout=4.0)
            except asyncio.TimeoutError:
                pass

    typing_task = asyncio.create_task(keep_typing_and_progress())
    try:
        result = await coro
    finally:
        stop_typing.set()
        typing_task.cancel()
        if progress_msg:
            try:
                await progress_msg.delete()
            except Exception:
                pass
    return result


async def upload_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a local file to Telegram. Usage: /upload /path/to/file"""
    if not is_allowed(update.effective_user.id):
        return

    args = context.args
    if not args:
        await update.effective_message.reply_text(
            "Usage: /upload <file_path>\n\n"
            "Place files in ~/clawd-local/ for easy access:\n"
            "Example: /upload ~/clawd-local/report.txt\n"
            "Example: /upload ~/clawd-local/myfile.zip"
        )
        return

    file_path = os.path.expanduser(" ".join(args))

    if not os.path.exists(file_path):
        await update.effective_message.reply_text(f"File not found: {file_path}")
        return

    file_size = os.path.getsize(file_path)
    if file_size > 50 * 1024 * 1024:  # 50MB Telegram limit
        await update.effective_message.reply_text(f"File too large ({file_size // 1024 // 1024}MB). Telegram limit is 50MB.")
        return

    # Check read permission before attempting upload
    if not os.access(file_path, os.R_OK):
        await update.effective_message.reply_text(
            f"⚠️ Permission denied: cannot read `{file_path}`\n\n"
            f"The bot runs as `openclaw` user. If the file is on Desktop or in a restricted folder, "
            f"copy it first:\n`cp {file_path} ~/clawd-local/`\n"
            f"Then: `/upload ~/clawd-local/{os.path.basename(file_path)}`"
        )
        return

    try:
        await update.effective_message.reply_text(f"📤 Uploading {os.path.basename(file_path)}...")
        with open(file_path, "rb") as f:
            await context.bot.send_document(
                chat_id=update.effective_chat.id,
                document=f,
                filename=os.path.basename(file_path),
                caption=f"{os.path.basename(file_path)} ({file_size // 1024}KB)",
            )
    except PermissionError:
        await update.effective_message.reply_text(
            f"⚠️ Permission denied: `{file_path}`\n"
            f"Copy to `~/clawd-local/` first, then upload from there."
        )
    except Exception as e:
        await update.effective_message.reply_text(f"Upload failed: {e}")


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _last_activity
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    text = update.effective_message.text if update.effective_message else None
    if not text:
        return

    effective_msg = update.effective_message
    thread_id = _get_message_thread_id(effective_msg)
    sender = update.effective_user
    sender_name = sender.username or sender.full_name or str(user_id)

    # Log incoming message
    log_telegram_message(
        chat_id=chat_id,
        direction="in",
        content=text,
        telegram_message_id=effective_msg.message_id if effective_msg else None,
        thread_id=thread_id,
        sender_id=user_id,
        sender_name=sender_name,
    )

    # Thread → project routing: if this thread is mapped, switch to that project
    thread_project = _resolve_thread_project(user_id, chat_id, thread_id)
    if thread_project and thread_project != get_active_project(user_id):
        set_active_project(user_id, thread_project)
        get_or_create_project_session(user_id, thread_project)
        get_or_create_project_chat_session(user_id, thread_project)

    # Reply-to-message context
    reply_msg = effective_msg.reply_to_message if effective_msg else None
    if reply_msg and reply_msg.text:
        quoted = reply_msg.text[:500]
        text = f"[Replying to: {quoted}]\n\n{text}"

    # Video URL detection: download + analyze before queuing
    msg_handler = handle_message
    video_url = extract_video_url(text)
    if video_url:
        video_local = None
        try:
            await update.effective_message.reply_text("Downloading video...")
            video_local = await download_video_from_url(video_url)
            text = await process_video(video_local, caption=text)
            msg_handler = handle_message_direct
        except Exception as e:
            logger.warning("Video URL download failed for %s: %s", video_url, e)
            await update.effective_message.reply_text(
                f"Could not download video ({e}). Proceeding with URL text only."
            )
        finally:
            if video_local:
                cleanup_temp_file(video_local)

    try:
        pending = queue_manager.pending_count
        if pending > 0:
            await update.effective_message.reply_text(f"⏳ Queued... ({pending} ahead of you)")

        result = await _run_with_progress(
            update, context,
            queue_manager.enqueue_prompt(user_id, text, msg_handler)
        )

        _last_activity = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        response_text, file_to_send, spawn_task = _unpack_result(result)
        for chunk in split_message(response_text):
            if _task_aborted.is_set():
                _task_aborted.clear()
                return
            await safe_reply_in_thread(update.message, chunk, thread_id)
            log_telegram_message(
                chat_id=chat_id, direction="out", content=chunk,
                thread_id=thread_id, sender_name="bot",
            )
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        await _send_file_if_requested(context, update.effective_chat.id, file_to_send)
        await _handle_spawn(user_id, update.effective_chat.id, spawn_task)
        asyncio.create_task(_maybe_auto_compact(user_id, update.effective_chat.id, context.bot))
    except QueueFullError:
        await update.effective_message.reply_text("🚫 Queue is full. Please wait a moment and try again.")
    except Exception as e:
        logger.exception("Error handling message")
        await update.effective_message.reply_text(f"Something went wrong: {e}")


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _last_activity
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    local_path = None
    try:
        photo = update.message.photo[-1]  # highest resolution
        local_path = await download_telegram_file(context.bot, photo.file_id, suffix=".jpg")
        caption = update.message.caption or ""
        prompt = await process_image(local_path, caption)

        pending = queue_manager.pending_count
        if pending > 0:
            await update.effective_message.reply_text(f"⏳ Queued... ({pending} ahead of you)")

        result = await _run_with_progress(
            update, context,
            queue_manager.enqueue_prompt(user_id, prompt, handle_message_direct)
        )
        _last_activity = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        response_text, file_to_send, spawn_task = _unpack_result(result)
        for chunk in split_message(response_text):
            if _task_aborted.is_set():
                _task_aborted.clear()
                return
            await safe_reply(update.message, chunk)
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        await _send_file_if_requested(context, update.effective_chat.id, file_to_send)
        await _handle_spawn(user_id, update.effective_chat.id, spawn_task)
    except QueueFullError:
        await update.effective_message.reply_text("🚫 Queue is full. Please wait a moment and try again.")
    except Exception as e:
        logger.exception("Error handling photo")
        await update.effective_message.reply_text(f"Something went wrong: {e}")
    finally:
        if local_path:
            cleanup_temp_file(local_path)


async def voice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _last_activity
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    local_path = None
    try:
        
        voice = update.message.voice or update.message.audio
        local_path = await download_telegram_file(context.bot, voice.file_id, suffix=".ogg")
        transcription = await transcribe_audio(local_path)
        await update.effective_message.reply_text(f"🎤 Transcribed: {transcription}")

        pending = queue_manager.pending_count
        if pending > 0:
            await update.effective_message.reply_text(f"⏳ Queued... ({pending} ahead of you)")

        result = await _run_with_progress(update, context, queue_manager.enqueue_prompt(user_id, transcription, handle_message_direct))
        _last_activity = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        response_text, file_to_send, spawn_task = _unpack_result(result)
        for chunk in split_message(response_text):
            if _task_aborted.is_set():
                _task_aborted.clear()
                return
            await safe_reply(update.message, chunk)
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        await _send_file_if_requested(context, update.effective_chat.id, file_to_send)
        await _handle_spawn(user_id, update.effective_chat.id, spawn_task)
    except QueueFullError:
        await update.effective_message.reply_text("🚫 Queue is full. Please wait a moment and try again.")
    except Exception as e:
        logger.exception("Error handling voice message")
        await update.effective_message.reply_text(f"Something went wrong: {e}")
    finally:
        if local_path:
            cleanup_temp_file(local_path)


async def video_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _last_activity
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    local_path = None
    try:
        video = update.message.video or update.message.video_note
        local_path = await download_telegram_file(context.bot, video.file_id, suffix=".mp4")

        caption = update.message.caption or ""
        prompt = await process_video(local_path, caption)

        if prompt.startswith("User sent a video but frame extraction failed"):
            await update.effective_message.reply_text(
                "Video received but ffmpeg not installed/working. Please send a screenshot instead."
            )
            return

        pending = queue_manager.pending_count
        if pending > 0:
            await update.effective_message.reply_text(f"⏳ Queued... ({pending} ahead of you)")

        result = await _run_with_progress(update, context, queue_manager.enqueue_prompt(user_id, prompt, handle_message_direct))
        _last_activity = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        response_text, file_to_send, spawn_task = _unpack_result(result)
        for chunk in split_message(response_text):
            if _task_aborted.is_set():
                _task_aborted.clear()
                return
            await safe_reply(update.message, chunk)
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        await _send_file_if_requested(context, update.effective_chat.id, file_to_send)
        await _handle_spawn(user_id, update.effective_chat.id, spawn_task)
    except QueueFullError:
        await update.effective_message.reply_text("🚫 Queue is full. Please wait a moment and try again.")
    except Exception as e:
        logger.exception("Error handling video")
        await update.effective_message.reply_text(f"Something went wrong: {e}")
    finally:
        if local_path:
            cleanup_temp_file(local_path)


async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _last_activity
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    local_path = None
    try:
        
        doc = update.message.document
        filename = doc.file_name or "unknown"

        if is_image_file(filename):
            local_path = await download_telegram_file(context.bot, doc.file_id, suffix=os.path.splitext(filename)[1])
            caption = update.message.caption or ""
            prompt = await process_image(local_path, caption)
        elif is_text_file(filename):
            local_path = await download_telegram_file(context.bot, doc.file_id, suffix=os.path.splitext(filename)[1])
            prompt = await read_text_file(local_path, filename)
        elif is_spreadsheet_file(filename):
            local_path = await download_telegram_file(context.bot, doc.file_id, suffix=os.path.splitext(filename)[1])
            prompt = await read_xlsx(local_path, filename)
        elif is_presentation_file(filename):
            local_path = await download_telegram_file(context.bot, doc.file_id, suffix=os.path.splitext(filename)[1])
            prompt = await read_pptx(local_path, filename)
        elif is_inbox_file(filename):
            size_mb = (doc.file_size or 0) / (1024 * 1024)
            if size_mb > 20:
                await update.effective_message.reply_text(
                    f"File is {size_mb:.0f} MB — Telegram bots can only download up to 20 MB. "
                    "Copy it to ~/3dprint/inbox/ on the Mac mini instead and tell me the filename."
                )
                return
            saved_path = await save_inbox_file(context.bot, doc.file_id, filename)
            await update.effective_message.reply_text(f"📥 Saved: {saved_path}")
            caption = update.message.caption or ""
            prompt = (
                f"User sent a file via Telegram, saved on disk at: {saved_path} "
                f"(original name: {filename}, {doc.file_size or 0} bytes). "
                "Do what the caption asks; if no caption, inspect the file and report what it is."
                + (f"\nUser caption: {caption}" if caption else "")
            )
        else:
            await update.effective_message.reply_text(f"Document type not supported: {filename}")
            return

        pending = queue_manager.pending_count
        if pending > 0:
            await update.effective_message.reply_text(f"⏳ Queued... ({pending} ahead of you)")

        result = await _run_with_progress(update, context, queue_manager.enqueue_prompt(user_id, prompt, handle_message_direct))
        _last_activity = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        response_text, file_to_send, spawn_task = _unpack_result(result)
        for chunk in split_message(response_text):
            if _task_aborted.is_set():
                _task_aborted.clear()
                return
            await safe_reply(update.message, chunk)
        if _task_aborted.is_set():
            _task_aborted.clear()
            return
        await _send_file_if_requested(context, update.effective_chat.id, file_to_send)
        await _handle_spawn(user_id, update.effective_chat.id, spawn_task)
    except QueueFullError:
        await update.effective_message.reply_text("🚫 Queue is full. Please wait a moment and try again.")
    except Exception as e:
        logger.exception("Error handling document")
        await update.effective_message.reply_text(f"Something went wrong: {e}")
    finally:
        if local_path:
            cleanup_temp_file(local_path)


async def agents_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /agents — list subagents, /agents kill <id> — kill a subagent."""
    if not is_allowed(update.effective_user.id):
        return
    args = context.args or []

    if args and args[0] == "kill" and len(args) >= 2:
        agent_id = args[1]
        if kill_subagent(agent_id):
            await update.effective_message.reply_text(f"Killed subagent {agent_id}")
        else:
            await update.effective_message.reply_text(f"Subagent {agent_id} not found or not running")
        return

    if args and args[0] == "clean":
        cleanup_done_subagents()
        await update.effective_message.reply_text("Cleaned up finished subagents.")
        return

    agents = list_subagents()
    if not agents:
        await update.effective_message.reply_text("No subagents running.")
        return

    lines = ["🤖 Subagents:\n"]
    for a in agents:
        elapsed = datetime.now() - a["started_at"]
        mins = int(elapsed.total_seconds() // 60)
        lines.append(
            f"  {a['id']} [{a['status']}] {mins}m — {a['task']}"
        )
    lines.append("\nUse /agents kill <id> to stop one.")
    await update.effective_message.reply_text("\n".join(lines))


async def thread_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/thread set <project> — tag current thread to a project.
    /thread list — list thread→project mappings.
    /thread clear — remove mapping for current thread."""
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    thread_id = _get_message_thread_id(update.message)
    args = context.args or []

    if not args or args[0] == "list":
        mappings = list_thread_projects(chat_id)
        if not mappings:
            await update.effective_message.reply_text("No thread→project mappings set.\n\nUse: /thread set <project>")
            return
        lines = ["Thread→Project mappings:\n"]
        for m in mappings:
            lines.append(f"  Thread {m['thread_id']} → {m['project_name']}")
        await update.effective_message.reply_text("\n".join(lines))
        return

    if args[0] == "set":
        if len(args) < 2:
            await update.effective_message.reply_text("Usage: /thread set <project_name>")
            return
        if thread_id is None:
            await update.effective_message.reply_text(
                "This message is not in a forum thread.\n"
                "Thread routing works in Telegram supergroups with Topics enabled."
            )
            return
        project_name = args[1].lower()
        set_thread_project(chat_id, thread_id, project_name)
        # Also switch active project
        set_active_project(user_id, project_name)
        get_or_create_project_session(user_id, project_name)
        get_or_create_project_chat_session(user_id, project_name)
        await update.effective_message.reply_text(
            f"Thread {thread_id} → project '{project_name}'\n"
            f"Messages in this thread will use the '{project_name}' project session."
        )
        return

    if args[0] == "clear":
        if thread_id is None:
            await update.effective_message.reply_text("No thread detected in this message.")
            return
        from memory import _connect as _mem_connect
        conn = _mem_connect()
        conn.execute("DELETE FROM thread_projects WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id))
        conn.commit()
        conn.close()
        await update.effective_message.reply_text(f"Cleared mapping for thread {thread_id}.")
        return

    await update.effective_message.reply_text(
        "Usage:\n"
        "/thread set <project> — tag this thread to a project\n"
        "/thread list — list all mappings\n"
        "/thread clear — remove mapping for this thread"
    )


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/search <keyword> — search past Telegram messages."""
    if not is_allowed(update.effective_user.id):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /search <keyword>")
        return
    query = " ".join(context.args)
    results = search_telegram_log(query, limit=10)
    if not results:
        await update.effective_message.reply_text(f"No messages found matching: {query}")
        return
    lines = [f"Search results for '{query}':\n"]
    for r in results:
        direction = "→" if r["direction"] == "out" else "←"
        ts = r["timestamp"][:16]
        sender = r["sender_name"] or ("bot" if r["direction"] == "out" else "?")
        snippet = r["content"][:200]
        thread_info = f" [thread {r['thread_id']}]" if r["thread_id"] else ""
        lines.append(f"{direction} [{ts}]{thread_info} {sender}: {snippet}")
    await update.effective_message.reply_text("\n\n".join(lines))


async def session_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /session <name>, /session new <name>, /session delete <name>."""
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    args = context.args or []

    if not args:
        # Show current project
        project_name = get_active_project(user_id)
        session_id = get_or_create_project_chat_session(user_id, project_name)
        messages = get_history(session_id, limit=9999)
        claude_sid = get_project_claude_session_id(user_id, project_name)
        await update.effective_message.reply_text(
            f"📁 Active project: {project_name}\n"
            f"💬 {len(messages)} messages\n"
            f"🤖 Claude session: {'active' if claude_sid else 'none'}\n\n"
            "Usage:\n"
            "/session <name> — switch to project\n"
            "/session delete <name> — delete project\n"
            "/sessions — list all projects"
        )
        return

    if args[0].lower() == "delete":
        if len(args) < 2:
            await update.effective_message.reply_text("Usage: /session delete <name>")
            return
        target = args[1].lower()
        active = get_active_project(user_id)
        if target == active:
            await update.effective_message.reply_text("Cannot delete the active project. Switch to another first.")
            return
        if delete_project_session(user_id, target):
            await update.effective_message.reply_text(f"🗑 Deleted project: {target}")
        else:
            await update.effective_message.reply_text(f"Project '{target}' not found.")
        return

    # Switch to (or create) project
    project_name = args[0].lower()
    set_active_project(user_id, project_name)
    ps = get_or_create_project_session(user_id, project_name)
    session_id = get_or_create_project_chat_session(user_id, project_name)
    messages = get_history(session_id, limit=9999)
    claude_sid = ps.get("claude_session_id")
    await update.effective_message.reply_text(
        f"📁 Switched to project: {project_name}\n"
        f"💬 {len(messages)} messages in this session\n"
        f"🤖 Claude session: {'active' if claude_sid else 'new'}"
    )


async def sessions_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List all project sessions."""
    if not is_allowed(update.effective_user.id):
        return
    user_id = update.effective_user.id
    sessions = list_project_sessions(user_id)
    if not sessions:
        project_name = get_active_project(user_id)
        await update.effective_message.reply_text(
            f"📁 Active project: {project_name} (no other sessions)\n\n"
            "Use /session <name> to create a new project."
        )
        return

    lines = ["📁 Your project sessions:\n"]
    for s in sessions:
        marker = " (active)" if s["is_active"] else ""
        claude = "🤖" if s["has_claude_session"] else ""
        last = s["last_used_at"][:16] if s["last_used_at"] else "never"
        lines.append(f"• {s['name']}{marker} — {s['message_count']} msgs, last: {last} {claude}")
    lines.append("\nUse /session <name> to switch.")
    await update.effective_message.reply_text("\n".join(lines))


async def context_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    from pathlib import Path
    loaded = []
    for f in CONTEXT_FILES:
        if Path(f).exists():
            loaded.append(f"✅ {Path(f).name}")
        else:
            loaded.append(f"❌ {Path(f).name} (missing)")
    daily_files = sorted(MEMORY_DIR.glob("*.md"), reverse=True)[:7] if MEMORY_DIR.exists() else []
    daily_str = f"{len(daily_files)} daily notes (last 7 days)" if daily_files else "no daily notes found"
    ctx = get_context()
    size_kb = len(ctx.encode()) / 1024
    msg = (
        "📚 Loaded context from OpenClaw workspace:\n\n"
        + "\n".join(loaded)
        + f"\n\n📅 Daily notes: {daily_str}"
        + f"\n📦 Total context size: {size_kb:.1f} KB"
        + "\n\nContext is injected into every Claude prompt automatically."
    )
    await update.effective_message.reply_text(msg)


async def _send_telegram_alert(text: str):
    """Send a watchdog alert via Telegram."""
    from telegram import Bot
    if TELEGRAM_CHAT_ID:
        bot = Bot(token=TELEGRAM_BOT_TOKEN)
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text)


def main():
    global _start_time

    if not TELEGRAM_BOT_TOKEN:
        print("Error: TELEGRAM_BOT_TOKEN not set. Copy .env.example to .env and configure it.")
        return

    # Set up log rotation
    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    os.makedirs(log_dir, exist_ok=True)
    setup_log_rotation(log_dir)

    init_db()
    _start_time = datetime.now(timezone.utc)

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("models", models_command))
    app.add_handler(CommandHandler("model", model_command))
    app.add_handler(CommandHandler("stop", stop_command))
    app.add_handler(CommandHandler("kill", kill_command, block=False))
    app.add_handler(CommandHandler("restart", restart_command))
    app.add_handler(CommandHandler("reset", reset_command))
    app.add_handler(CommandHandler("new", new_command))
    app.add_handler(CommandHandler("clear", clear_command))
    app.add_handler(CommandHandler("brainstorm", brainstorm_command))
    app.add_handler(CommandHandler("compact", compact_command))
    app.add_handler(CommandHandler("history", history_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("session", session_command))
    app.add_handler(CommandHandler("sessions", sessions_command))
    app.add_handler(CommandHandler("upload", upload_command))
    app.add_handler(CommandHandler("agents", agents_command))
    app.add_handler(CommandHandler("context", context_command))
    app.add_handler(CommandHandler("thread", thread_command))
    app.add_handler(CommandHandler("search", search_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message_handler))
    app.add_handler(MessageHandler(filters.PHOTO, photo_handler))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, voice_handler))
    app.add_handler(MessageHandler(filters.VIDEO | filters.VIDEO_NOTE, video_handler))
    app.add_handler(MessageHandler(filters.Document.ALL, document_handler))

    async def post_init(application):
        global bot_instance
        bot_instance = application.bot
        queue_manager.start()
        asyncio.create_task(run_watchdog(interval_seconds=60, send_alert=_send_telegram_alert))
        try:
            await application.bot.set_my_commands(BOT_COMMANDS)
            logger.info("Registered %d bot commands with Telegram.", len(BOT_COMMANDS))
        except Exception:
            logger.exception("Failed to register bot commands")
        logger.info("Queue manager and watchdog started.")

    app.post_init = post_init

    logger.info("Bot started. Polling for messages...")
    try:
        app.run_polling(stop_signals=None)
    except (KeyboardInterrupt, SystemExit):
        pass
    except RuntimeError as e:
        if "event loop" in str(e).lower():
            pass  # Suppress harmless event loop closed error on shutdown
        else:
            raise


if __name__ == "__main__":
    main()
