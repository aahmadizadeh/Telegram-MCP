"""A personal Telegram bot that lets you chat with Claude."""

import logging
import os
from collections import defaultdict

import anthropic
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("CLAUDE_EFFORT", "low")
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "You are Claude, chatting with the user through Telegram. Keep replies "
    "concise and use plain text or simple Markdown.",
)
# Comma-separated Telegram user IDs allowed to use the bot. Empty = anyone.
ALLOWED_USER_IDS = {
    int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
}
MAX_HISTORY_MESSAGES = int(os.environ.get("MAX_HISTORY_MESSAGES", "40"))
TELEGRAM_LIMIT = 4096

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("claude-bot")

# Reads ANTHROPIC_API_KEY from the environment.
claude = anthropic.AsyncAnthropic()

# chat_id -> list of {"role": ..., "content": ...}. Kept in memory only.
histories: dict[int, list] = defaultdict(list)


def is_allowed(update: Update) -> bool:
    user = update.effective_user
    return not ALLOWED_USER_IDS or (user is not None and user.id in ALLOWED_USER_IDS)


def trim(history: list) -> None:
    """Keep the last N messages, starting on a user turn."""
    if len(history) > MAX_HISTORY_MESSAGES:
        del history[: len(history) - MAX_HISTORY_MESSAGES]
    while history and history[0]["role"] != "user":
        history.pop(0)


def chunks(text: str, size: int = TELEGRAM_LIMIT):
    while text:
        if len(text) <= size:
            yield text
            return
        cut = text.rfind("\n", 0, size)
        if cut <= 0:
            cut = size
        yield text[:cut]
        text = text[cut:].lstrip("\n")


async def ask_claude(history: list) -> str:
    response = await claude.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        messages=history,
        output_config={"effort": EFFORT},
        # If the main model declines, the API retries on a suitable fallback model.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        return "Sorry, I can't help with that one."
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if response.stop_reason == "max_tokens":
        text += "\n\n(reply cut off: it hit the length limit)"
    return text or "(no reply)"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_allowed(update):
        await update.message.reply_text(
            f"Sorry, this bot is private. Your user ID is {user.id}."
        )
        return
    await update.message.reply_text(
        "Hi! Send me a message and Claude will answer.\n"
        "/reset clears the conversation.\n"
        f"Your Telegram user ID is {user.id}."
    )


async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    histories.pop(update.effective_chat.id, None)
    await update.message.reply_text("Conversation cleared.")


async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Your Telegram user ID is {update.effective_user.id}.")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        await update.message.reply_text("Sorry, this bot is private.")
        return

    chat_id = update.effective_chat.id
    history = histories[chat_id]
    history.append({"role": "user", "content": update.message.text})
    trim(history)

    await context.bot.send_chat_action(chat_id, ChatAction.TYPING)
    try:
        reply = await ask_claude(history)
    except anthropic.RateLimitError:
        history.pop()
        await update.message.reply_text("Rate limited by the Claude API, try again shortly.")
        return
    except anthropic.APIStatusError as e:
        history.pop()
        log.exception("Claude API error")
        await update.message.reply_text(f"Claude API error ({e.status_code}).")
        return
    except anthropic.APIConnectionError:
        history.pop()
        await update.message.reply_text("Couldn't reach the Claude API, try again.")
        return

    history.append({"role": "assistant", "content": reply})
    for part in chunks(reply):
        await update.message.reply_text(part)


def main() -> None:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Bot running with model %s. Press Ctrl+C to stop.", MODEL)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
