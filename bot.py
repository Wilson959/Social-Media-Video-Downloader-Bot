#!/usr/bin/env python3
"""
Instagram Reels Telegram downloader.
CBGram handles Telegram MTProto; yt-dlp extracts media; FFprobe inspects output.

Run:
    python bot.py

Only download content you own or are authorized to access. This bot does not
bypass private-account restrictions, DRM, or other access controls.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from cbgram import Client, filters
from cbgram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pyrogram.errors import FloodWait
from yt_dlp import YoutubeDL

load_dotenv()

# ----------------------------- Configuration -----------------------------

def env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be >= {minimum}")
    return value


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, str(default)).strip().lower()
    return raw in {"1", "true", "yes", "on"}


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID_RAW = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
if not BOT_TOKEN or not API_ID_RAW or not API_HASH:
    raise RuntimeError("Set BOT_TOKEN, API_ID and API_HASH in the environment.")
try:
    API_ID = int(API_ID_RAW)
except ValueError as exc:
    raise RuntimeError("API_ID must be an integer.") from exc

BOT_NAME = os.getenv("BOT_NAME", "Instagram_Reels_Bot")
ADMIN_IDS = {
    int(item.strip())
    for item in os.getenv("ADMIN_IDS", "").split(",")
    if item.strip().isdigit()
}
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/app/data/downloads"))
SESSION_DIR = Path(os.getenv("SESSION_DIR", "/app/data/sessions"))
LOG_DIR = Path(os.getenv("LOG_DIR", "/app/data/logs"))
MAX_FILE_SIZE_MB = env_int("MAX_FILE_SIZE_MB", 1900)
MAX_CONCURRENT_DOWNLOADS = env_int("MAX_CONCURRENT_DOWNLOADS", 1)
MAX_CONCURRENT_UPLOADS = env_int("MAX_CONCURRENT_UPLOADS", 1)
DOWNLOAD_TIMEOUT = env_int("DOWNLOAD_TIMEOUT", 600)
UPLOAD_TIMEOUT = env_int("UPLOAD_TIMEOUT", 1800)
KEEP_FILES = env_bool("KEEP_FILES", False)
AUTO_CLEANUP = env_bool("AUTO_CLEANUP", True)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
COOKIES_FILE = os.getenv("INSTAGRAM_COOKIES_FILE", "").strip()
CONFIGURED_REGION = os.getenv("DEPLOY_REGION", "singapore").strip()

for directory in (DOWNLOAD_DIR, SESSION_DIR, LOG_DIR):
    directory.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_DIR / "bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("cbgram-instagram-bot")

# ----------------------------- Resource detection -------------------------

def memory_limit_mb() -> int | None:
    """Best-effort cgroup /proc memory limit; None means unknown."""
    candidates = (
        Path("/sys/fs/cgroup/memory.max"),
        Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
    )
    for path in candidates:
        try:
            raw = path.read_text().strip()
            if raw == "max":
                continue
            value = int(raw)
            if value > 0 and value < (1 << 60):
                return value // (1024 * 1024)
        except (OSError, ValueError):
            pass
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def render_report() -> str:
    is_render = os.getenv("RENDER", "").lower() == "true" or bool(
        os.getenv("RENDER_SERVICE_ID")
    )
    cpu = os.getenv("RENDER_CPU_COUNT") or str(os.cpu_count() or 1)
    ram = memory_limit_mb()
    disk = shutil.disk_usage(DOWNLOAD_DIR)
    try:
        import cbgram
        cbgram_version = getattr(cbgram, "__version__", "installed")
    except Exception:
        cbgram_version = "unknown"
    try:
        import cbcrypto
        crypto_status = "available"
        crypto_version = getattr(cbcrypto, "__version__", "installed")
    except Exception as exc:
        crypto_status = f"unavailable ({type(exc).__name__})"
        crypto_version = "unknown"
    try:
        import yt_dlp
        ytdlp_version = yt_dlp.version.__version__
    except Exception:
        ytdlp_version = "unknown"
    try:
        ffmpeg_version = shutil.which("ffmpeg") or "not found"
    except Exception:
        ffmpeg_version = "unknown"

    return (
        "\n========== CBGRAM × CBCRYPTO ==========\n"
        f"Hosting: {'Render' if is_render else 'Other/container'}\n"
        f"Service: {os.getenv('RENDER_SERVICE_NAME', 'local-or-unknown')}\n"
        f"Service type: {os.getenv('RENDER_SERVICE_TYPE', 'unknown')}\n"
        f"Region configured: {CONFIGURED_REGION} (not runtime-verified)\n"
        f"CPU count: {cpu}\n"
        f"Memory limit/total: {str(ram) + ' MB' if ram else 'unknown'}\n"
        f"Python: {sys.version.split()[0]}\n"
        f"CBGram: {cbgram_version}\n"
        f"CBCrypto: {crypto_status} ({crypto_version})\n"
        f"yt-dlp: {ytdlp_version}\n"
        f"FFmpeg: {ffmpeg_version}\n"
        f"Free storage: {disk.free // (1024 * 1024)} MB\n"
        f"Download concurrency: {MAX_CONCURRENT_DOWNLOADS}\n"
        f"Upload concurrency: {MAX_CONCURRENT_UPLOADS}\n"
        "======================================"
    )

# ----------------------------- Downloader ---------------------------------

INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
# Instagram share URLs are short redirect links, e.g. /share/GKbCPRXXy.
# Keep the accepted paths narrow; yt-dlp follows Instagram's redirect to the
# underlying Reel/post when the link is publicly or otherwise legitimately
# accessible to the configured downloader session.
INSTAGRAM_PATH = re.compile(
    r"^/(?:reel|reels|p|tv|share)/[A-Za-z0-9_-]+/?$",
    re.IGNORECASE,
)


def validate_instagram_url(value: str) -> str:
    value = value.strip().strip("<>\"'")
    # Remove common punctuation copied after a URL in a sentence.
    value = value.rstrip(".,;!?)\\]")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(
            "Send a complete Instagram URL, such as "
            "https://www.instagram.com/share/CODE"
        )
    if (parsed.hostname or "").lower() not in INSTAGRAM_HOSTS:
        raise ValueError("Only Instagram URLs are accepted.")
    if parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError("Instagram URL contains an unsupported authority or port.")
    if not INSTAGRAM_PATH.fullmatch(parsed.path):
        raise ValueError(
            "Unsupported Instagram link. Send a /share/, /reel/, /reels/, /p/ "
            "or /tv/ URL."
        )
    # Preserve query parameters because Instagram share links may need them
    # for redirect resolution. Fragments are not sent to the server.
    return value


def _yt_dlp_download(url: str, folder: Path, progress_state: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    folder.mkdir(parents=True, exist_ok=True)
    opts: dict[str, Any] = {
        "format": "bestvideo*+bestaudio/best",
        "outtmpl": str(folder / "%(id)s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "overwrites": True,
        "restrictfilenames": True,
        "progress_hooks": [
            lambda data: progress_state.update({
                "status": data.get("status", "downloading"),
                "downloaded": data.get("downloaded_bytes", 0),
                "total": data.get("total_bytes") or data.get("total_bytes_estimate") or 0,
                "speed": data.get("速度") or data.get("速度_str") or data.get("speed") or 0,
                "eta": data.get("eta"),
            })
        ],
    }
    if COOKIES_FILE:
        cookie_path = Path(COOKIES_FILE)
        if cookie_path.is_file():
            opts["cookiefile"] = str(cookie_path)

    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

    candidates = [
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() not in {".part", ".ytdl", ".json"}
    ]
    if not candidates:
        raise RuntimeError("yt-dlp finished but no media file was produced.")
    media = max(candidates, key=lambda p: p.stat().st_size)
    return media, info


async def download_instagram(url: str, folder: Path, state: dict[str, Any]):
    return await asyncio.wait_for(
        asyncio.to_thread(_yt_dlp_download, url, folder, state),
        timeout=DOWNLOAD_TIMEOUT,
    )


async def probe_media(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "error", "-show_entries",
        "format=duration,size,format_name:stream=codec_type,codec_name,width,height,r_frame_rate",
        "-of", "json", str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return {}


def format_bytes(value: int | float | None) -> str:
    if not value:
        return "—"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def media_summary(path: Path, probe: dict[str, Any]) -> str:
    fmt = probe.get("format", {})
    streams = probe.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    width, height = video.get("width"), video.get("height")
    resolution = f"{width}×{height}" if width and height else "Unknown"
    duration = fmt.get("duration")
    duration_text = f"{int(float(duration)) // 60}:{int(float(duration)) % 60:02d}" if duration else "Unknown"
    return (
        f"File: {path.name}\n"
        f"Resolution: {resolution}\n"
        f"Duration: {duration_text}\n"
        f"Size: {format_bytes(path.stat().st_size)}\n"
        f"Container: {fmt.get('format_name', path.suffix.lstrip('.'))}"
    )

# ----------------------------- Telegram bot -------------------------------

download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
upload_semaphore = asyncio.Semaphore(MAX_CONCURRENT_UPLOADS)
active_users: set[int] = set()
last_request: dict[int, float] = {}
RATE_LIMIT_SECONDS = 8
PROGRESS_EDIT_INTERVAL = 3.0

app = Client(
    BOT_NAME,
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=str(SESSION_DIR),
)

HOME_KEYBOARD = InlineKeyboardMarkup([
    [InlineKeyboardButton("📥 Download Reel", callback_data="download_help")],
    [InlineKeyboardButton("❓ Help", callback_data="help")],
])


@app.on_message(filters.private & filters.command("start"))
async def start_handler(client, message):
    await message.reply_text(
        "⚡ **CBGRAM × CBCRYPTO — INSTAGRAM DOWNLOADER**\n\n"
        "Send me a public or otherwise accessible Instagram Reel URL. "
        "I'll retrieve the best available source media and send it back "
        "without unnecessary re-encoding.\n\n"
        "Only download content you own or are authorized to use.",
        reply_markup=HOME_KEYBOARD,
    )


@app.on_message(filters.private & filters.command("help"))
async def help_handler(client, message):
    await message.reply_text(
        "**How to use**\n"
        "1. Copy an Instagram Reel URL.\n"
        "2. Send the URL here.\n"
        "3. Wait for download and Telegram upload to finish.\n\n"
        "Supported links: instagram.com/reel/, /p/ and /tv/.\n"
        "Private content requiring unauthorized access and DRM bypass are not supported."
    )


@app.on_callback_query()
async def callback_handler(client, query):
    if query.data == "download_help":
        await query.answer("Send an Instagram Reel URL in this chat.")
    elif query.data == "help":
        await query.answer("Send an Instagram Reel URL. Use /help for instructions.")
    else:
        await query.answer()


async def edit_progress(message, text: str):
    try:
        await message.edit_text(text, disable_web_page_preview=True)
    except Exception as exc:
        # Telegram may reject identical or too-frequent edits.
        log.debug("Progress edit skipped: %s", exc)


@app.on_message(filters.private & filters.text & ~filters.command(["start", "help"]))
async def url_handler(client, message):
    user_id = message.from_user.id if message.from_user else message.chat.id
    now = time.monotonic()

    if user_id in ADMIN_IDS or not ADMIN_IDS:
        pass
    # ADMIN_IDS is informational/admin-only; the downloader remains available
    # to all users unless ALLOWED_USER_IDS is configured.
    allowed_raw = os.getenv("ALLOWED_USER_IDS", "").strip()
    if allowed_raw:
        allowed = {int(x.strip()) for x in allowed_raw.split(",") if x.strip().isdigit()}
        if user_id not in allowed:
            await message.reply_text("⛔ You are not authorized to use this bot.")
            return

    if now - last_request.get(user_id, 0) < RATE_LIMIT_SECONDS:
        await message.reply_text("Please wait a few seconds before sending another link.")
        return
    last_request[user_id] = now

    try:
        url = validate_instagram_url(message.text)
    except ValueError as exc:
        await message.reply_text(f"⚠️ {exc}")
        return

    if user_id in active_users:
        await message.reply_text("You already have a download running. Please wait for it to finish.")
        return

    active_users.add(user_id)
    job_dir = Path(tempfile.mkdtemp(prefix=f"ig_{user_id}_", dir=DOWNLOAD_DIR))
    status = await message.reply_text("🔎 Checking Instagram link…")
    download_state: dict[str, Any] = {"status": "starting", "downloaded": 0, "total": 0, "speed": 0, "eta": None}

    try:
        async with download_semaphore:
            await edit_progress(status, "📥 **Downloading Instagram media…**\nPreparing the best available source.")
            download_task = asyncio.create_task(download_instagram(url, job_dir, download_state))
            while not download_task.done():
                await asyncio.sleep(PROGRESS_EDIT_INTERVAL)
                state = download_state
                total = int(state.get("total") or 0)
                downloaded = int(state.get("downloaded") or 0)
                pct = min(100, downloaded * 100 / total) if total else 0
                speed = state.get("speed") or 0
                eta = state.get("eta")
                eta_text = f"{int(eta)}s" if isinstance(eta, (int, float)) else "—"
                await edit_progress(
                    status,
                    "📥 **Downloading Instagram media**\n"
                    f"Progress: {pct:.1f}%\n"
                    f"Downloaded: {format_bytes(downloaded)} / {format_bytes(total)}\n"
                    f"Speed: {format_bytes(speed)}/s\n"
                    f"ETA: {eta_text}",
                )
            media_path, info = await download_task

        file_size = media_path.stat().st_size
        if file_size > MAX_FILE_SIZE_MB * 1024 * 1024:
            raise RuntimeError(
                f"File is {format_bytes(file_size)}; configured limit is {MAX_FILE_SIZE_MB} MB."
            )

        await edit_progress(status, "🔍 Inspecting downloaded media…")
        probe = await probe_media(media_path)
        title = str(info.get("title") or info.get("id") or "Instagram Reel")[:180]
        summary = media_summary(media_path, probe)
        caption = f"✅ **{title}**\n\n{summary}\n\n⚡ Delivered using CBGram"

        async with upload_semaphore:
            upload_started = time.monotonic()
            last_edit = 0.0

            async def upload_progress(current: int, total: int, *args):
                nonlocal last_edit
                now_upload = time.monotonic()
                if now_upload - last_edit < PROGRESS_EDIT_INTERVAL and current < total:
                    return
                last_edit = now_upload
                percent = current * 100 / total if total else 0
                elapsed = max(now_upload - upload_started, 0.1)
                speed = current / elapsed
                await edit_progress(
                    status,
                    "⚡ **Uploading through CBGram**\n"
                    f"Progress: {percent:.1f}%\n"
                    f"Uploaded: {format_bytes(current)} / {format_bytes(total)}\n"
                    f"Average speed: {format_bytes(speed)}/s",
                )

            await edit_progress(status, "⚡ **Uploading through CBGram…**")
            try:
                await asyncio.wait_for(
                    client.send_video(
                        chat_id=message.chat.id,
                        video=str(media_path),
                        caption=caption,
                        supports_streaming=True,
                        progress=upload_progress,
                    ),
                    timeout=UPLOAD_TIMEOUT,
                )
            except Exception as video_exc:
                log.warning("send_video failed; trying document fallback: %s", video_exc)
                await asyncio.wait_for(
                    client.send_document(
                        chat_id=message.chat.id,
                        document=str(media_path),
                        caption=caption,
                        progress=upload_progress,
                    ),
                    timeout=UPLOAD_TIMEOUT,
                )

        await edit_progress(status, "✅ **Delivered successfully!**\n\n" + summary)

    except asyncio.TimeoutError:
        log.exception("Job timed out for user %s", user_id)
        await edit_progress(status, "⏱️ The operation timed out. Please try again later.")
    except Exception as exc:
        log.exception("Download/upload failed for user %s", user_id)
        safe_error = str(exc).replace(BOT_TOKEN, "[REDACTED]")[:700]
        await edit_progress(status, f"❌ **Unable to process this link.**\n`{safe_error}`")
    finally:
        active_users.discard(user_id)
        if AUTO_CLEANUP and not KEEP_FILES:
            try:
                shutil.rmtree(job_dir, ignore_errors=True)
            except Exception:
                log.exception("Temporary directory cleanup failed")
        elif KEEP_FILES:
            log.info("KEEP_FILES enabled; retained media in %s", job_dir)


def main():
    print(render_report(), flush=True)
    log.info("Starting %s", BOT_NAME)

    # This bot uses Telegram long polling and does not expose an HTTP port.
    # On Render it must run as a Background Worker, not a Web Service.
    if os.getenv("RENDER", "").lower() == "true" and os.getenv("RENDER_SERVICE_TYPE", "").lower() == "web":
        log.warning(
            "Render reports service type=web. This bot is a long-polling worker; "
            "change the Render service to Background Worker."
        )

    # Telegram can temporarily rate-limit bot authorization (FLOOD_WAIT_X).
    # Do not restart rapidly: disconnect any half-open session, wait the full
    # server-specified interval, then retry. Once authorized, app.run() owns
    # the normal polling and shutdown lifecycle.
    while True:
        try:
            app.run()
            break
        except FloodWait as exc:
            wait_seconds = max(
                int(getattr(exc, "value", 0) or getattr(exc, "x", 0) or 1), 1
            )
            log.error(
                "Telegram authorization rate-limited this bot (FLOOD_WAIT). "
                "Waiting %s seconds before retrying; do not restart the service.",
                wait_seconds,
            )
            try:
                loop = asyncio.get_event_loop()
                if getattr(app, "is_connected", False):
                    loop.run_until_complete(app.disconnect())
            except Exception as cleanup_exc:
                log.warning("Session cleanup after FloodWait was skipped: %s", cleanup_exc)
            time.sleep(wait_seconds + 3)
            log.info("Telegram wait elapsed; retrying bot authorization.")


if __name__ == "__main__":
    main()
