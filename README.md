# Telegram Claude Bot

A small personal Telegram bot that forwards your messages to Claude and sends back the replies. It remembers the conversation per chat (in memory) until you send `/reset` or restart it.

## 1. Get a Telegram bot token

1. In Telegram, open a chat with [@BotFather](https://t.me/BotFather).
2. Send `/newbot`, pick a display name and a username ending in `bot`.
3. BotFather replies with a token like `123456789:ABC...`. Keep it secret.

## 2. Get a Claude API key

1. Sign in at [platform.claude.com](https://platform.claude.com) (a Claude Console account, separate from claude.ai) and add billing credits.
2. Create a key under **Settings → API keys**. It starts with `sk-ant-`.

## 3. Run it

Needs Python 3.10+.

```bash
git clone <this repo>
cd telegram-claude-bot
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env      # then fill in the two keys
python bot.py
```

Open your bot in Telegram and send `/start`. It tells you your Telegram user ID: put it in `ALLOWED_USER_IDS` in `.env` and restart, so only you can use the bot (and your API credits).

Or with Docker:

```bash
docker build -t claude-bot .
docker run -d --restart unless-stopped --env-file .env claude-bot
```

## Commands

- `/start` – greeting and your user ID
- `/reset` – forget the current conversation
- `/whoami` – show your user ID

## Settings (`.env`)

| Variable | Default | What it does |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | required | Token from BotFather |
| `ANTHROPIC_API_KEY` | required | Claude API key |
| `ALLOWED_USER_IDS` | empty (anyone) | Comma-separated Telegram user IDs allowed to chat |
| `CLAUDE_MODEL` | `claude-opus-5-5` | Model to use, e.g. `claude-sonnet-5-5` or `claude-haiku-5-5` for cheaper replies |
| `CLAUDE_EFFORT` | `low` | `low`, `medium`, `high`, `xhigh` or `max`: higher thinks harder but is slower and costs more |
| `SYSTEM_PROMPT` | short default | Instructions that shape Claude's replies |
| `MAX_HISTORY_MESSAGES` | `40` | How many past messages are sent with each request |

If Claude declines a request, the bot asks the API to retry on a fallback model automatically (`fallbacks: "default"`).

## Movie scanner: find the movies in a channel's videos

`movie_scanner.py` reads a Telegram channel **with your own account**, so it works for any private channel you can open in the app (no admin rights needed). For each video post it downloads the video, takes a few still frames, transcribes the speech on your computer with Whisper (free), and asks Claude which movies or series the video talks about. Results land in `output/movies.csv` (opens in Excel) and `output/movies.json`, with a link back to each post. Posts already scanned are skipped next time, so you can stop and resume.

### Setup (once)

1. Go to [my.telegram.org](https://my.telegram.org), sign in with your phone number, open **API development tools**, and create an app (any name). Copy the **api_id** and **api_hash** into `.env` as `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`.
2. `pip install -r requirements.txt` (same as above). No separate ffmpeg install is needed.
3. Make sure `ANTHROPIC_API_KEY` is in `.env`.

### Run

```bash
python movie_scanner.py --list-channels              # shows your channels and their IDs
python movie_scanner.py --channel -1001234567890 --limit 10   # try the newest 10 posts first
python movie_scanner.py --channel -1001234567890     # the whole channel
```

The first run asks for your phone number and the login code Telegram sends you, then saves a `scanner.session` file so you aren't asked again. **Treat `scanner.session` like a password**: it gives access to your Telegram account. It's in `.gitignore`, so it won't be uploaded.

The first run also downloads the Whisper model (about 500 MB for `small`). If the videos aren't in English and the transcripts look poor, set `WHISPER_MODEL=medium` or `large-v3`. Long videos take a while to transcribe on a CPU.

**Cost:** each video is one Claude request with about 8 images plus the transcript, roughly a few cents per video on Opus 5.5. Set `CLAUDE_MODEL=claude-sonnet-5-5` to halve that.

## Keeping it running

The bot uses long polling, so it needs no public URL. Run it on any always-on machine: a home server, a Raspberry Pi, or a small cloud VM / container host (Railway, Fly.io, Render, etc.) using the Dockerfile.
