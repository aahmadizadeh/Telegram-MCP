"""Scan a private Telegram channel's videos and list the movies they talk about.

Reads the channel with YOUR Telegram account (any channel you can open in the
app works, no admin rights needed). For each video it:
  1. downloads it to a temp folder,
  2. grabs a few still frames,
  3. transcribes the speech locally with Whisper (free, runs on your PC),
  4. sends caption + transcript + frames to Claude, which names the movies.

Results go to movies.csv and movies.json. Already-scanned posts are skipped on
the next run, so you can stop and resume any time.

Usage:
  python movie_scanner.py --list-channels          # find your channel's ID
  python movie_scanner.py --channel -1001234567890 # scan it
  python movie_scanner.py --channel -100123... --limit 20
"""

import argparse
import asyncio
import base64
import csv
import io
import json
import logging
import os
import tempfile
from pathlib import Path

import anthropic
import av
from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv()

API_ID = os.environ.get("TELEGRAM_API_ID")
API_HASH = os.environ.get("TELEGRAM_API_HASH")
MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("SCANNER_EFFORT", "medium")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")
FRAMES_PER_VIDEO = int(os.environ.get("FRAMES_PER_VIDEO", "8"))
MAX_VIDEO_MB = int(os.environ.get("MAX_VIDEO_MB", "500"))
MAX_TRANSCRIPT_CHARS = 40_000

OUT_DIR = Path(os.environ.get("SCANNER_OUTPUT_DIR", "output"))
STATE_FILE = OUT_DIR / "scanned.json"
JSON_OUT = OUT_DIR / "movies.json"
CSV_OUT = OUT_DIR / "movies.csv"

logging.basicConfig(format="%(asctime)s %(levelname)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
log = logging.getLogger("scanner")

MOVIE_SCHEMA = {
    "type": "object",
    "properties": {
        "movies": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Best-known English title"},
                    "original_title": {"type": "string", "description": "Original-language title, or empty"},
                    "year": {"type": "string", "description": "Release year, or empty if unsure"},
                    "kind": {"type": "string", "enum": ["movie", "tv_series", "documentary", "other"]},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "evidence": {"type": "string", "description": "Short note: what in the video points to it"},
                },
                "required": ["title", "original_title", "year", "kind", "confidence", "evidence"],
                "additionalProperties": False,
            },
        },
        "video_summary": {"type": "string", "description": "One sentence on what the video is about"},
    },
    "required": ["movies", "video_summary"],
    "additionalProperties": False,
}

PROMPT = """You are looking at one video post from a Telegram channel about films.
Below are the post's caption, a speech transcript of the video (it may be in any
language and may contain transcription errors), and still frames from the video.

List every movie or series the video talks about, recommends, reviews, or shows
clips from. Use the transcript, on-screen text, posters, actors you can see, and
the caption. Don't list a title you merely guess at without evidence; if you are
unsure, include it with confidence "low". If no movie is discussed, return an
empty list.

Caption:
{caption}

Transcript:
{transcript}
"""


# ---------- video processing ----------

def extract_frames(path: Path, count: int) -> list[str]:
    """Return `count` evenly spaced frames as base64 JPEGs."""
    frames = []
    with av.open(str(path)) as container:
        if not container.streams.video:
            return frames
        stream = container.streams.video[0]
        duration = (
            float(stream.duration * stream.time_base)
            if stream.duration
            else (container.duration or 0) / av.time_base
        )
        if duration <= 0:
            duration = 1
        for i in range(count):
            t = duration * (i + 0.5) / count
            container.seek(int(t / stream.time_base), stream=stream, any_frame=False, backward=True)
            for frame in container.decode(stream):
                if frame.time is None or frame.time >= t - 0.5:
                    img = frame.to_image()
                    img.thumbnail((1024, 1024))
                    buf = io.BytesIO()
                    img.convert("RGB").save(buf, format="JPEG", quality=80)
                    frames.append(base64.b64encode(buf.getvalue()).decode())
                    break
    return frames


_whisper = None


def transcribe(path: Path) -> str:
    global _whisper
    if WHISPER_MODEL.lower() == "off":
        return ""
    from faster_whisper import WhisperModel

    if _whisper is None:
        log.info("Loading Whisper model '%s' (first run downloads it)...", WHISPER_MODEL)
        _whisper = WhisperModel(WHISPER_MODEL, device="auto", compute_type="int8")
    try:
        segments, info = _whisper.transcribe(str(path), vad_filter=True)
        text = " ".join(s.text.strip() for s in segments)
    except Exception as e:  # e.g. video without an audio track
        log.warning("Transcription failed: %s", e)
        return ""
    return text[:MAX_TRANSCRIPT_CHARS]


# ---------- Claude ----------

claude = anthropic.AsyncAnthropic()


async def identify_movies(caption: str, transcript: str, frames: list[str]) -> dict:
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": f}}
        for f in frames
    ]
    content.append({
        "type": "text",
        "text": PROMPT.format(caption=caption or "(none)", transcript=transcript or "(no speech found)"),
    })
    response = await claude.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        messages=[{"role": "user", "content": content}],
        output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": MOVIE_SCHEMA}},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        return {"movies": [], "video_summary": "(Claude declined this video)"}
    text = "".join(b.text for b in response.content if b.type == "text")
    return json.loads(text)


# ---------- output ----------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    rows = []
    for key, entry in sorted(state.items()):
        for m in entry["result"]["movies"]:
            rows.append({
                "channel": entry["channel"],
                "message_id": entry["message_id"],
                "date": entry["date"],
                "link": entry["link"],
                **m,
            })
    JSON_OUT.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    fields = ["channel", "message_id", "date", "link", "title", "original_title", "year",
              "kind", "confidence", "evidence"]
    # utf-8-sig so Excel on Windows shows non-English titles correctly
    with CSV_OUT.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def post_link(entity, msg_id: int) -> str:
    if getattr(entity, "username", None):
        return f"https://t.me/{entity.username}/{msg_id}"
    return f"https://t.me/c/{entity.id}/{msg_id}"


def is_video(msg) -> bool:
    if msg.video or msg.video_note:
        return True
    doc = msg.document
    return bool(doc and (doc.mime_type or "").startswith("video/"))


# ---------- main ----------

def parse_channel(value: str):
    value = value.strip()
    if value.lstrip("-").isdigit():
        return int(value)
    return value  # @username, t.me link or exact title is resolved below


async def resolve_channel(client: TelegramClient, value):
    if isinstance(value, str) and not value.startswith(("@", "http", "t.me")):
        async for d in client.iter_dialogs():
            if d.name == value:
                return d.entity
    return await client.get_entity(value)


async def run(args) -> None:
    if not API_ID or not API_HASH:
        raise SystemExit("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env (from https://my.telegram.org).")

    client = TelegramClient("scanner", int(API_ID), API_HASH)
    await client.start()  # first run asks for your phone number and login code

    if args.list_channels:
        async for d in client.iter_dialogs():
            if d.is_channel:
                print(f"{d.id:>16}  {d.name}")
        await client.disconnect()
        return

    entity = await resolve_channel(client, parse_channel(args.channel))
    name = getattr(entity, "title", str(entity.id))
    log.info("Scanning '%s'", name)
    state = load_state()
    done = found = 0

    with tempfile.TemporaryDirectory() as tmp:
        async for msg in client.iter_messages(entity, limit=args.limit):
            if not is_video(msg):
                continue
            key = f"{entity.id}:{msg.id}"
            if key in state and not args.rescan:
                continue
            size_mb = (msg.file.size or 0) / 1_048_576 if msg.file else 0
            if size_mb > MAX_VIDEO_MB:
                log.warning("Skipping post %s: video is %.0f MB (MAX_VIDEO_MB=%s)", msg.id, size_mb, MAX_VIDEO_MB)
                continue

            log.info("Post %s (%.1f MB): downloading...", msg.id, size_mb)
            path = Path(await client.download_media(msg, file=tmp + os.sep))
            try:
                frames = await asyncio.to_thread(extract_frames, path, FRAMES_PER_VIDEO)
                log.info("Post %s: transcribing...", msg.id)
                transcript = await asyncio.to_thread(transcribe, path)
                log.info("Post %s: asking Claude...", msg.id)
                result = await identify_movies(msg.message or "", transcript, frames)
            except anthropic.APIError as e:
                log.error("Post %s: Claude API error, will retry next run: %s", msg.id, e)
                continue
            finally:
                path.unlink(missing_ok=True)

            state[key] = {
                "channel": name,
                "message_id": msg.id,
                "date": msg.date.isoformat(),
                "link": post_link(entity, msg.id),
                "result": result,
            }
            save_state(state)
            done += 1
            found += len(result["movies"])
            titles = ", ".join(m["title"] for m in result["movies"]) or "none"
            log.info("Post %s: %s", msg.id, titles)

    await client.disconnect()
    log.info("Done. %d new videos scanned, %d movies found. See %s and %s", done, found, CSV_OUT, JSON_OUT)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--channel", help="Channel ID (from --list-channels), @username, t.me link, or exact name")
    p.add_argument("--list-channels", action="store_true", help="Print your channels and their IDs")
    p.add_argument("--limit", type=int, default=None, help="Only look at the newest N posts")
    p.add_argument("--rescan", action="store_true", help="Re-analyze videos already scanned")
    args = p.parse_args()
    if not args.list_channels and not args.channel:
        p.error("give --channel or --list-channels")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
