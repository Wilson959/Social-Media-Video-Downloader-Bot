from __future__ import annotations

# ============================================================================
# bot/__init__.py
# ============================================================================

# ============================================================================
# bot/progress.py
# ============================================================================
import time


def format_bytes(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0:
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def format_download_progress(
    title: str,
    quality: str,
    resolution: str,
    fmt: str,
    downloaded_bytes: int,
    total_bytes: int | None,
    started_at: float,
    eta_sec: float | None,
) -> str:
    elapsed = max(0.001, time.monotonic() - started_at)
    speed = downloaded_bytes / elapsed
    pct = (downloaded_bytes / total_bytes * 100.0) if total_bytes and total_bytes > 0 else 0.0
    eta_str = f"{int(eta_sec)}s" if eta_sec is not None else "n/a"
    return (
        "📥 Downloading Instagram Reel\n\n"
        f"Title: {title}\n"
        f"Quality: {quality}\n"
        f"Resolution: {resolution}\n"
        f"Format: {fmt}\n\n"
        f"Progress: {pct:.1f}%\n"
        f"Downloaded: {format_bytes(downloaded_bytes)}\n"
        f"Speed: {format_bytes(int(speed))}/s\n"
        f"ETA: {eta_str}"
    )


def format_upload_progress(uploaded_bytes: int, total_bytes: int, started_at: float) -> str:
    elapsed = max(0.001, time.monotonic() - started_at)
    speed = uploaded_bytes / elapsed
    pct = (uploaded_bytes / total_bytes * 100.0) if total_bytes > 0 else 0.0
    remaining = max(0, total_bytes - uploaded_bytes)
    eta_str = f"{int(remaining / speed)}s" if speed > 1 else "n/a"
    return (
        "⚡ Uploading through CBGram\n\n"
        f"Progress: {pct:.1f}%\n"
        f"Uploaded: {format_bytes(uploaded_bytes)}\n"
        f"Speed: {format_bytes(int(speed))}/s\n"
        f"ETA: {eta_str}"
    )


def format_completion_message(
    filename: str,
    resolution: str,
    filesize_bytes: int,
    duration_sec: float,
    fmt: str,
) -> str:
    return (
        "✅ DOWNLOAD COMPLETED\n\n"
        f"File: {filename}\n"
        f"Resolution: {resolution}\n"
        f"Size: {format_bytes(filesize_bytes)}\n"
        f"Duration: {duration_sec:.1f}s\n"
        f"Format: {fmt}"
    )


# ============================================================================
# utils/__init__.py
# ============================================================================

# ============================================================================
# utils/logger.py
# ============================================================================
import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SECRET_PATTERNS = (
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)(bot_token|api_hash|cookie|authorization)\s*=\s*[^\s]+"),
)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        for pattern in _SECRET_PATTERNS:
            rendered = pattern.sub("[REDACTED]", rendered)
        return rendered


def setup_logging(log_dir: Path, level_name: str = "INFO") -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("reels_bot")
    logger.setLevel(getattr(logging, level_name.upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    formatter = RedactingFormatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logger.addHandler(console)

    file_handler = RotatingFileHandler(
        log_dir / "bot.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    return logger


# ============================================================================
# utils/validators.py
# ============================================================================
import ipaddress
from urllib.parse import urlparse

_REEL_PATTERN = re.compile(
    r"^https?://(?:www\.)?instagram\.com/(?:reel|reels|p)/([A-Za-z0-9_-]{5,32})/?(?:\?.*)?$"
)
_ALLOWED_HOSTS = {"instagram.com", "www.instagram.com"}
_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def validate_instagram_reel_url(raw_url: str) -> tuple[bool, str | None, str]:
    if not raw_url or len(raw_url) > 2048:
        return False, None, "URL is empty or too long."

    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)

    if parsed.scheme not in {"http", "https"}:
        return False, None, "Only HTTP/HTTPS URLs are allowed."

    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_HOSTS:
        return False, None, "URL host is not in the Instagram allowlist."

    if parsed.username or parsed.password:
        return False, None, "Credentials in URL are not allowed."

    try:
        ipaddress.ip_address(host)
        return False, None, "IP-address URLs are blocked."
    except ValueError:
        pass

    match = _REEL_PATTERN.match(cleaned)
    if not match:
        return False, None, "URL does not match a supported Instagram Reel/post path."

    return True, match.group(1), "ok"


def sanitize_filename(name: str, fallback: str = "reel", max_len: int = 96) -> str:
    base = Path_name = name.replace("\\", "_").replace("/", "_")
    sanitized = _UNSAFE_FILENAME_CHARS.sub("_", Path_name).strip("._")
    if not sanitized:
        sanitized = fallback
    return sanitized[:max_len]


# ============================================================================
# utils/cleanup.py
# ============================================================================
def remove_files_safely(paths: list[Path], protected_roots: list[Path], logger: logging.Logger) -> None:
    resolved_roots = [root.resolve() for root in protected_roots]
    for path in paths:
        try:
            resolved = path.resolve()
            if any(resolved == root for root in resolved_roots):
                logger.warning("Refused to delete protected root directory: %s", resolved)
                continue
            if resolved.is_file():
                resolved.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove file %s: %s", path, exc)


# ============================================================================
# database/__init__.py
# ============================================================================

# ============================================================================
# database/sqlite.py
# ============================================================================
import aiosqlite


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                preferred_mode TEXT NOT NULL DEFAULT 'auto',
                keep_files INTEGER NOT NULL DEFAULT 0,
                downloads_count INTEGER NOT NULL DEFAULT 0,
                bytes_transferred INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS download_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                shortcode TEXT NOT NULL,
                status TEXT NOT NULL,
                error_message TEXT,
                file_size INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def record_completion(self, user_id: int, shortcode: str, file_size: int) -> None:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        await self._conn.execute(
            """
            INSERT INTO users (user_id, downloads_count, bytes_transferred)
            VALUES (?, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                downloads_count = downloads_count + 1,
                bytes_transferred = bytes_transferred + excluded.bytes_transferred,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, file_size),
        )
        await self._conn.execute(
            "INSERT INTO download_jobs (user_id, shortcode, status, file_size) VALUES (?, ?, 'completed', ?)",
            (user_id, shortcode, file_size),
        )
        await self._conn.commit()

    async def record_failure(self, user_id: int, shortcode: str, error_message: str) -> None:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        await self._conn.execute(
            "INSERT INTO download_jobs (user_id, shortcode, status, error_message) VALUES (?, ?, 'failed', ?)",
            (user_id, shortcode, error_message[:500]),
        )
        await self._conn.commit()

    async def get_stats(self) -> tuple[int, int, int]:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        async with self._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(downloads_count), 0), COALESCE(SUM(bytes_transferred), 0) FROM users"
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]), int(row[1]), int(row[2])


# ============================================================================
# downloader/__init__.py
# ============================================================================

# ============================================================================
# downloader/metadata.py
# ============================================================================
import asyncio
import json
import shutil
from dataclasses import dataclass


@dataclass(slots=True)
class MediaProbe:
    container: str
    duration_sec: float
    width: int
    height: int
    fps: float
    video_codec: str | None
    audio_codec: str | None
    pixel_format: str | None
    size_bytes: int


async def probe_media(path: Path, timeout_sec: float = 30.0) -> MediaProbe:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe executable not found in PATH")

    proc = await asyncio.create_subprocess_exec(
        ffprobe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed (rc={proc.returncode}): {stderr.decode(errors='replace')[:300]}")

    payload = json.loads(stdout.decode("utf-8"))
    streams = payload.get("streams", [])
    fmt = payload.get("format", {})

    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})

    fps = 0.0
    r_frame_rate = video.get("r_frame_rate", "0/1")
    if "/" in r_frame_rate:
        num, den = r_frame_rate.split("/", 1)
        if num.isdigit() and den.isdigit() and int(den) > 0:
            fps = int(num) / int(den)

    return MediaProbe(
        container=str(fmt.get("format_name", "unknown")),
        duration_sec=float(fmt.get("duration") or 0.0),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=round(fps, 3),
        video_codec=video.get("codec_name"),
        audio_codec=audio.get("codec_name"),
        pixel_format=video.get("pix_fmt"),
        size_bytes=path.stat().st_size,
    )


# ============================================================================
# downloader/extractor.py
# ============================================================================
from typing import Any
import yt_dlp


@dataclass(slots=True)
class ExtractedReelInfo:
    shortcode: str
    title: str
    uploader: str
    duration_sec: float
    ext: str
    width: int | None
    height: int | None
    fps: float | None
    filesize_approx: int | None
    has_thumbnail: bool


class ReelExtractor:
    async def inspect(self, url: str, shortcode: str, timeout_sec: float = 60.0) -> ExtractedReelInfo:
        def _extract() -> dict[str, Any]:
            opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "noplaylist": True,
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise RuntimeError("yt-dlp returned non-dict metadata")
                return info

        info = await asyncio.wait_for(asyncio.to_thread(_extract), timeout=timeout_sec)
        return ExtractedReelInfo(
            shortcode=shortcode,
            title=str(info.get("title") or f"reel_{shortcode}"),
            uploader=str(info.get("uploader") or info.get("channel") or "unknown"),
            duration_sec=float(info.get("duration") or 0.0),
            ext=str(info.get("ext") or "mp4"),
            width=info.get("width"),
            height=info.get("height"),
            fps=info.get("fps"),
            filesize_approx=info.get("filesize") or info.get("filesize_approx"),
            has_thumbnail=bool(info.get("thumbnail")),
        )


# ============================================================================
# downloader/instagram.py
# ============================================================================
from typing import Callable


@dataclass(slots=True)
class DownloadResult:
    info: ExtractedReelInfo
    media_path: Path
    thumbnail_path: Path | None
    probe: MediaProbe


ProgressCallback = Callable[[dict[str, Any]], None]


class InstagramDownloader:
    def __init__(self, max_file_size_bytes: int, timeout_sec: int) -> None:
        self.max_file_size_bytes = max_file_size_bytes
        self.timeout_sec = timeout_sec
        self.extractor = ReelExtractor()

    async def download_reel(
        self,
        url: str,
        shortcode: str,
        output_dir: Path,
        thumb_dir: Path,
        progress_cb: ProgressCallback | None = None,
    ) -> DownloadResult:
        info = await self.extractor.inspect(url, shortcode, timeout_sec=min(60.0, float(self.timeout_sec)))
        if info.filesize_approx and info.filesize_approx > self.max_file_size_bytes:
            raise ValueError(f"Estimated size {info.filesize_approx} exceeds limit {self.max_file_size_bytes}")

        safe_stem = sanitize_filename(f"{shortcode}_{info.title}", fallback=shortcode)
        out_template = str(output_dir / f"{safe_stem}.%(ext)s")
        loop = asyncio.get_running_loop()

        def _hook(payload: dict[str, Any]) -> None:
            if progress_cb is not None:
                loop.call_soon_threadsafe(progress_cb, payload)

        def _download() -> tuple[Path, Path | None]:
            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "format": "bv*+ba/b",
                "merge_output_format": "mp4",
                "outtmpl": out_template,
                "writethumbnail": True,
                "postprocessors": [
                    {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
                ],
                "progress_hooks": [_hook],
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])

            candidates = sorted(
                [p for p in output_dir.glob(f"{safe_stem}.*") if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}],
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
            if not candidates:
                raise RuntimeError("Downloaded media file was not found after yt-dlp run")
            media_file = candidates[0]

            thumb_file: Path | None = None
            for ext in (".jpg", ".jpeg", ".webp", ".png"):
                candidate = output_dir / f"{safe_stem}{ext}"
                if candidate.is_file():
                    target = thumb_dir / f"{safe_stem}.jpg"
                    candidate.replace(target)
                    thumb_file = target
                    break
            return media_file, thumb_file

        media_path, thumb_path = await asyncio.wait_for(
            asyncio.to_thread(_download),
            timeout=float(self.timeout_sec),
        )
        size_bytes = media_path.stat().st_size
        if size_bytes > self.max_file_size_bytes:
            raise ValueError(f"Downloaded file {size_bytes} exceeds max limit {self.max_file_size_bytes}")

        probe = await probe_media(media_path)
        return DownloadResult(info=info, media_path=media_path, thumbnail_path=thumb_path, probe=probe)


# ============================================================================
# core/__init__.py
# ============================================================================

# ============================================================================
# core/media_storage.py
# ============================================================================
import uuid


@dataclass(slots=True)
class JobWorkspace:
    job_id: str
    download_dir: Path
    thumbnail_dir: Path
    temp_dir: Path
    artifacts: list[Path]


class MediaStorage:
    def __init__(self, config: BotConfig) -> None:
        self.config = config

    def ensure_dirs(self) -> None:
        for path in (
            self.config.session_dir,
            self.config.database_path.parent,
            self.config.download_dir,
            self.config.thumbnail_dir,
            self.config.temp_dir,
            self.config.log_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def create_job_workspace(self, user_id: int, shortcode: str) -> JobWorkspace:
        job_id = f"{user_id}_{shortcode}_{uuid.uuid4().hex[:8]}"
        dl = self.config.download_dir / job_id
        th = self.config.thumbnail_dir / job_id
        tmp = self.config.temp_dir / job_id
        dl.mkdir(parents=True, exist_ok=True)
        th.mkdir(parents=True, exist_ok=True)
        tmp.mkdir(parents=True, exist_ok=True)
        return JobWorkspace(job_id=job_id, download_dir=dl, thumbnail_dir=th, temp_dir=tmp, artifacts=[])

    def cleanup_workspace(self, workspace: JobWorkspace, logger) -> None:
        if not self.config.auto_cleanup or self.config.keep_files:
            return
        protected = [self.config.session_dir, self.config.database_path.parent, self.config.log_dir]
        remove_files_safely(workspace.artifacts, protected, logger)
        for directory in (workspace.download_dir, workspace.thumbnail_dir, workspace.temp_dir):
            try:
                if directory.exists():
                    for child in directory.iterdir():
                        if child.is_file():
                            child.unlink(missing_ok=True)
                    directory.rmdir()
            except OSError:
                pass


# ============================================================================
# core/task_manager.py
# ============================================================================
from collections import defaultdict


class TaskManager:
    def __init__(self, max_downloads: int, max_uploads: int, max_per_user: int) -> None:
        self.download_sem = asyncio.Semaphore(max(1, max_downloads))
        self.upload_sem = asyncio.Semaphore(max(1, max_uploads))
        self.max_per_user = max(1, max_per_user)
        self._user_active: dict[int, int] = defaultdict(int)
        self._lock = asyncio.Lock()

    async def acquire_user_slot(self, user_id: int) -> bool:
        async with self._lock:
            if self._user_active[user_id] >= self.max_per_user:
                return False
            self._user_active[user_id] += 1
            return True

    async def release_user_slot(self, user_id: int) -> None:
        async with self._lock:
            if self._user_active[user_id] > 0:
                self._user_active[user_id] -= 1


# ============================================================================
# core/cbgram_client.py
# ============================================================================
import importlib


class CBGramRuntimeError(RuntimeError):
    pass


def inspect_cbgram_exports() -> dict[str, Any]:
    cbgram_mod = importlib.import_module("cbgram")
    cbcrypto_mod = importlib.import_module("cbcrypto")
    return {
        "cbgram_module": cbgram_mod,
        "cbcrypto_module": cbcrypto_mod,
        "client_cls": getattr(cbgram_mod, "Client", None),
        "filters": getattr(cbgram_mod, "filters", None),
        "inline_markup": getattr(cbgram_mod, "InlineKeyboardMarkup", None),
        "inline_button": getattr(cbgram_mod, "InlineKeyboardButton", None),
    }


def build_cbgram_client(
    session_name: str,
    session_dir: Path,
    api_id: int,
    api_hash: str,
    bot_token: str,
) -> Any:
    exports = inspect_cbgram_exports()
    client_cls = exports["client_cls"]
    if client_cls is None:
        raise CBGramRuntimeError("cbgram.Client was not found in installed cbgram package")

    session_dir.mkdir(parents=True, exist_ok=True)
    # Verified against the installed wheel before production run:
    # python -c "import inspect, cbgram; print(inspect.signature(cbgram.Client.__init__))"
    return client_cls(
        name=str(session_dir / session_name),
        api_id=api_id,
        api_hash=api_hash,
        bot_token=bot_token,
    )


# ============================================================================
# core/transfer_engine.py
# ============================================================================
@dataclass(slots=True)
class UploadResult:
    delivered: bool
    message_id: int | None
    mode: str


class TelegramTransferEngine:
    """
    Gated MTProto upload wrapper for CBGram.

    Actual Client.send_video / Client.send_document signatures, progress
    callback parameters, and FileType constructors are NOT verified in this
    session and must be confirmed against the installed cbgram wheel before
    enabling live uploads.
    """

    def __init__(self, client: Any) -> None:
        self.client = client

    async def upload_reel(
        self,
        chat_id: int,
        media_path: Path,
        probe: MediaProbe,
        caption: str,
        thumbnail_path: Path | None = None,
        force_document: bool = False,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> UploadResult:
        if not media_path.is_file() or media_path.stat().st_size == 0:
            raise ValueError("Media file is missing or empty")

        _ = (chat_id, probe, caption, thumbnail_path, force_document, progress_cb)
        raise NotImplementedError(
            "CBGram MTProto upload call is gated pending API verification. "
            "Inspect cbgram.Client.send_video / send_document and cbgram file types "
            "in your target container before enabling live delivery."
        )


# ============================================================================
# bot/filters.py
# ============================================================================
class AccessGuard:
    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self._last_request: dict[int, float] = defaultdict(float)

    def is_authorized(self, user_id: int) -> bool:
        if not self.config.allowed_user_ids:
            return True
        return user_id in self.config.allowed_user_ids or user_id in self.config.admin_ids

    def check_rate_limit(self, user_id: int) -> tuple[bool, float]:
        if user_id in self.config.admin_ids or self.config.rate_limit_seconds <= 0:
            return True, 0.0
        now = time.monotonic()
        elapsed = now - self._last_request[user_id]
        if elapsed < self.config.rate_limit_seconds:
            return False, self.config.rate_limit_seconds - elapsed
        self._last_request[user_id] = now
        return True, 0.0


# ============================================================================
# bot/keyboards.py
# ============================================================================
def build_start_keyboard() -> Any:
    exports = inspect_cbgram_exports()
    markup_cls = exports["inline_markup"]
    button_cls = exports["inline_button"]
    if markup_cls is None or button_cls is None:
        return None
    return markup_cls(
        [
            [
                button_cls("📥 Download Reel", callback_data="menu:download"),
                button_cls("⚙️ Settings", callback_data="menu:settings"),
            ],
            [
                button_cls("📊 Statistics", callback_data="menu:stats"),
                button_cls("❓ Help", callback_data="menu:help"),
            ],
        ]
    )


def build_completion_keyboard() -> Any:
    exports = inspect_cbgram_exports()
    markup_cls = exports["inline_markup"]
    button_cls = exports["inline_button"]
    if markup_cls is None or button_cls is None:
        return None
    return markup_cls(
        [
            [
                button_cls("📥 Another Reel", callback_data="menu:download"),
                button_cls("📊 Statistics", callback_data="menu:stats"),
            ]
        ]
    )


# ============================================================================
# bot/handlers.py
# ============================================================================
START_TEXT = (
    "⚡ INSTAGRAM REELS DOWNLOADER\n\n"
    "Welcome to the high-quality Instagram downloader.\n"
    "Send an Instagram Reel URL to begin."
)


@dataclass(slots=True)
class BotContext:
    config: BotConfig
    db: Database
    storage: MediaStorage
    tasks: TaskManager
    downloader: InstagramDownloader
    transfer: TelegramTransferEngine
    guard: AccessGuard
    logger: logging.Logger


async def handle_url_job(ctx: BotContext, user_id: int, chat_id: int, raw_url: str) -> str:
    if not ctx.guard.is_authorized(user_id):
        return "Access denied for this account."

    allowed, wait_sec = ctx.guard.check_rate_limit(user_id)
    if not allowed:
        return f"Rate limit active. Retry in {wait_sec:.1f}s."

    ok, shortcode, reason = validate_instagram_reel_url(raw_url)
    if not ok or not shortcode:
        return f"Invalid Instagram URL: {reason}"

    if not await ctx.tasks.acquire_user_slot(user_id):
        return "You already have an active download in progress."

    workspace = ctx.storage.create_job_workspace(user_id, shortcode)
    started_at = time.monotonic()

    try:
        async with ctx.tasks.download_sem:
            def _on_progress(payload: dict) -> None:
                downloaded = int(payload.get("downloaded_bytes") or 0)
                total = payload.get("total_bytes") or payload.get("total_bytes_estimate")
                eta = payload.get("eta")
                _ = format_download_progress(
                    title=shortcode,
                    quality="best",
                    resolution="source",
                    fmt="mp4",
                    downloaded_bytes=downloaded,
                    total_bytes=int(total) if total else None,
                    started_at=started_at,
                    eta_sec=float(eta) if eta is not None else None,
                )

            result = await ctx.downloader.download_reel(
                url=raw_url.strip(),
                shortcode=shortcode,
                output_dir=workspace.download_dir,
                thumb_dir=workspace.thumbnail_dir,
                progress_cb=_on_progress,
            )

        workspace.artifacts.append(result.media_path)
        if result.thumbnail_path:
            workspace.artifacts.append(result.thumbnail_path)

        caption = format_completion_message(
            filename=result.media_path.name,
            resolution=f"{result.probe.width}x{result.probe.height}",
            filesize_bytes=result.probe.size_bytes,
            duration_sec=result.probe.duration_sec,
            fmt=result.probe.container,
        )

        async with ctx.tasks.upload_sem:
            await ctx.transfer.upload_reel(
                chat_id=chat_id,
                media_path=result.media_path,
                probe=result.probe,
                caption=caption,
                thumbnail_path=result.thumbnail_path,
            )

        await ctx.db.record_completion(user_id, shortcode, result.probe.size_bytes)
        return caption
    except NotImplementedError as exc:
        await ctx.db.record_failure(user_id, shortcode, str(exc))
        return "Download succeeded and passed FFprobe, but MTProto upload is gated until CBGram signatures are verified."
    except Exception as exc:
        ctx.logger.exception("Reel job failed for user=%s shortcode=%s", user_id, shortcode)
        await ctx.db.record_failure(user_id, shortcode, type(exc).__name__)
        return f"Processing failed: {type(exc).__name__}"
    finally:
        await ctx.tasks.release_user_slot(user_id)
        ctx.storage.cleanup_workspace(workspace, ctx.logger)


def register_handlers(client: object, ctx: BotContext) -> None:
    # Bind @client.on_message and @client.on_callback_query once CBGram filter/decorator
    # signatures are verified in the target environment.
    _ = (client, ctx, build_start_keyboard, build_completion_keyboard, asyncio)


# ============================================================================
# tests/test_config.py
# ============================================================================
import pytest

from config import BotConfig


def test_config_requires_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("API_ID", raising=False)
    monkeypatch.delenv("API_HASH", raising=False)
    with pytest.raises(ValueError):
        BotConfig.from_env()


def test_config_parses_valid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:ABCdef_valid_token_value")
    monkeypatch.setenv("API_ID", "12345")
    monkeypatch.setenv("API_HASH", "0123456789abcdef0123456789abcdef")
    cfg = BotConfig.from_env()
    assert cfg.api_id == 12345
    assert cfg.max_file_size_bytes == 1900 * 1024 * 1024


# ============================================================================
# tests/test_validators.py
# ============================================================================
def test_valid_reel_url() -> None:
    ok, shortcode, _ = validate_instagram_reel_url("https://www.instagram.com/reel/ABC123xyz/")
    assert ok is True
    assert shortcode == "ABC123xyz"


def test_rejects_non_instagram_and_ssrf() -> None:
    assert validate_instagram_reel_url("http://127.0.0.1/reel/ABC123xyz/")[0] is False
    assert validate_instagram_reel_url("https://evil.com/reel/ABC123xyz/")[0] is False


def test_sanitize_filename() -> None:
    assert sanitize_filename("../../etc/passwd") == ".._.._etc_passwd"


# ============================================================================
# tests/test_downloader.py
# ============================================================================
def test_workspace_creation_and_cleanup(tmp_path: Path) -> None:
    cfg = BotConfig(
        bot_token="123:abc",
        api_id=1,
        api_hash="hash",
        download_dir=tmp_path / "downloads",
        thumbnail_dir=tmp_path / "thumbs",
        temp_dir=tmp_path / "temp",
        session_dir=tmp_path / "sessions",
        database_path=tmp_path / "db" / "bot.db",
        log_dir=tmp_path / "logs",
    )
    storage = MediaStorage(cfg)
    storage.ensure_dirs()
    ws = storage.create_job_workspace(42, "REEL123")
    assert ws.download_dir.is_dir()
    sample = ws.download_dir / "REEL123.mp4"
    sample.write_bytes(b"mp4-bytes")
    ws.artifacts.append(sample)
    storage.cleanup_workspace(ws, logger=__import__("logging").getLogger("test"))
    assert not sample.exists()
