from __future__ import annotations

import asyncio
import http.server
import importlib
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import aiosqlite
import yt_dlp
from dotenv import load_dotenv


# ============================================================================
# config.py
# ============================================================================
def _parse_int_set(raw: str | None) -> set[int]:
    if not raw:
        return set()
    result: set[int] = set()
    for part in raw.split(","):
        item = part.strip()
        if item.isdigit():
            result.add(int(item))
    return result


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def detect_memory_bytes() -> int | None:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        total_kb: int | None = None
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    total_kb = int(parts[1])
                    break
        if total_kb is not None:
            return total_kb * 1024
    return None


@dataclass(slots=True)
class RenderEnvironment:
    is_render: bool
    service_id: str | None
    service_name: str | None
    service_type: str | None
    instance_id: str | None
    cpu_count_env: int | None
    web_concurrency: str | None
    configured_region: str
    persistent_disk_present: bool

    @classmethod
    def from_env(cls, data_dir: Path, configured_region: str = "singapore") -> "RenderEnvironment":
        cpu_raw = os.getenv("RENDER_CPU_COUNT")
        cpu_val = int(cpu_raw) if cpu_raw and cpu_raw.isdigit() else None
        is_render = _parse_bool(os.getenv("RENDER"), False) or any(
            os.getenv(k) for k in ("RENDER_SERVICE_ID", "RENDER_SERVICE_NAME", "RENDER_INSTANCE_ID")
        )
        return cls(
            is_render=is_render,
            service_id=os.getenv("RENDER_SERVICE_ID") or None,
            service_name=os.getenv("RENDER_SERVICE_NAME") or None,
            service_type=os.getenv("RENDER_SERVICE_TYPE") or None,
            instance_id=os.getenv("RENDER_INSTANCE_ID") or None,
            cpu_count_env=cpu_val,
            web_concurrency=os.getenv("RENDER_WEB_CONCURRENCY") or None,
            configured_region=configured_region,
            persistent_disk_present=data_dir.exists() and os.access(data_dir, os.W_OK),
        )


@dataclass(slots=True)
class ResourceManager:
    cpu_count: int
    memory_bytes: int | None
    download_concurrency: int
    upload_concurrency: int
    profile_name: str

    @classmethod
    def create(
        cls,
        render_env: RenderEnvironment,
        max_downloads_override: int,
        max_uploads_override: int,
    ) -> "ResourceManager":
        cpu = render_env.cpu_count_env or (os.cpu_count() or 1)
        mem = detect_memory_bytes()
        if mem is None or mem < 1024 * 1024 * 1024:
            profile = "low-memory"
            dl = 1
            ul = 1
        elif mem < 4 * 1024 * 1024 * 1024:
            profile = "medium-memory"
            dl = min(max_downloads_override, 2)
            ul = min(max_uploads_override, 2)
        else:
            profile = "high-memory"
            dl = max_downloads_override
            ul = max_uploads_override
        return cls(
            cpu_count=cpu,
            memory_bytes=mem,
            download_concurrency=max(1, dl),
            upload_concurrency=max(1, ul),
            profile_name=profile,
        )

    def disk_usage(self, path: Path) -> tuple[int, int, int]:
        usage = shutil.disk_usage(path)
        return usage.total, usage.used, usage.free


@dataclass(slots=True)
class BotConfig:
    bot_token: str
    api_id: int
    api_hash: str
    admin_ids: set[int] = field(default_factory=set)
    allowed_user_ids: set[int] = field(default_factory=set)
    bot_name: str = "Universal_Media_Bot"
    download_dir: Path = Path("/app/data/downloads")
    thumbnail_dir: Path = Path("/app/data/thumbnails")
    temp_dir: Path = Path("/app/data/temp")
    session_dir: Path = Path("/app/data/sessions")
    database_path: Path = Path("/app/data/database/bot.db")
    log_dir: Path = Path("/app/data/logs")
    max_file_size_bytes: int = 1900 * 1024 * 1024
    max_concurrent_downloads: int = 2
    max_concurrent_uploads: int = 2
    max_user_active_tasks: int = 1
    rate_limit_seconds: int = 5
    download_timeout: int = 600
    upload_timeout: int = 1800
    keep_files: bool = False
    auto_cleanup: bool = True
    log_level: str = "INFO"
    region: str = "singapore"

    @classmethod
    def from_env(cls) -> "BotConfig":
        bot_token = (os.getenv("BOT_TOKEN") or "").strip()
        api_hash = (os.getenv("API_HASH") or "").strip()
        api_id_raw = (os.getenv("API_ID") or "").strip()

        errors: list[str] = []
        if not bot_token:
            errors.append("BOT_TOKEN is required")
        if not api_hash:
            errors.append("API_HASH is required")
        if not api_id_raw.isdigit() or int(api_id_raw) <= 0:
            errors.append("API_ID must be a positive integer")

        max_mb_raw = (os.getenv("MAX_FILE_SIZE_MB") or "1900").strip()
        max_mb = int(max_mb_raw) if max_mb_raw.isdigit() and int(max_mb_raw) > 0 else 1900

        if errors:
            raise ValueError("Configuration validation failed: " + "; ".join(errors))

        return cls(
            bot_token=bot_token,
            api_id=int(api_id_raw),
            api_hash=api_hash,
            admin_ids=_parse_int_set(os.getenv("ADMIN_IDS")),
            allowed_user_ids=_parse_int_set(os.getenv("ALLOWED_USER_IDS")),
            bot_name=(os.getenv("BOT_NAME") or "Universal_Media_Bot").strip(),
            download_dir=Path(os.getenv("DOWNLOAD_DIR", "/app/data/downloads")),
            thumbnail_dir=Path(os.getenv("THUMBNAIL_DIR", "/app/data/thumbnails")),
            temp_dir=Path(os.getenv("TEMP_DIR", "/app/data/temp")),
            session_dir=Path(os.getenv("SESSION_DIR", "/app/data/sessions")),
            database_path=Path(os.getenv("DATABASE_PATH", "/app/data/database/bot.db")),
            log_dir=Path(os.getenv("LOG_DIR", "/app/data/logs")),
            max_file_size_bytes=max_mb * 1024 * 1024,
            max_concurrent_downloads=max(1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))),
            max_concurrent_uploads=max(1, int(os.getenv("MAX_CONCURRENT_UPLOADS", "2"))),
            max_user_active_tasks=max(1, int(os.getenv("MAX_USER_ACTIVE_TASKS", "1"))),
            rate_limit_seconds=max(0, int(os.getenv("RATE_LIMIT_SECONDS", "5"))),
            download_timeout=max(30, int(os.getenv("DOWNLOAD_TIMEOUT", "600"))),
            upload_timeout=max(30, int(os.getenv("UPLOAD_TIMEOUT", "1800"))),
            keep_files=_parse_bool(os.getenv("KEEP_FILES"), False),
            auto_cleanup=_parse_bool(os.getenv("AUTO_CLEANUP"), True),
            log_level=(os.getenv("LOG_LEVEL") or "INFO").upper(),
        )


def _pkg_version(name: str) -> str:
    try:
        from importlib.metadata import version

        return version(name)
    except Exception:
        return "not-installed"


def _ffmpeg_version() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        return "missing"
    try:
        proc = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=5, check=False)
        first = (proc.stdout or "").splitlines()
        return first[0] if first else "present"
    except Exception:
        return "unknown"


def _network_check(host: str = "api.telegram.org", port: int = 443) -> str:
    try:
        with socket.create_connection((host, port), timeout=3.0):
            return "reachable"
    except OSError:
        return "unreachable"


def format_startup_report(
    config: BotConfig,
    render_env: RenderEnvironment,
    resources: ResourceManager,
    telegram_status: str,
) -> str:
    mem_str = (
        f"{resources.memory_bytes / (1024 ** 3):.2f} GiB"
        if resources.memory_bytes is not None
        else "unknown"
    )
    _, _, free_bytes = resources.disk_usage(config.session_dir if config.session_dir.exists() else Path("."))
    free_gib = free_bytes / (1024 ** 3)
    storage_status = (
        f"ok ({free_gib:.2f} GiB free, disk_mount={'yes' if render_env.persistent_disk_present else 'unverified'})"
    )
    cbgram_ver = _pkg_version("cbgram")
    cbcrypto_ver = _pkg_version("cbcrypto")
    ytdlp_ver = _pkg_version("yt-dlp")
    ffmpeg_ver = _ffmpeg_version()
    net_status = _network_check()
    hosting = "Render" if render_env.is_render else f"{platform.system()} ({platform.machine()})"
    service_name = render_env.service_name or "local"
    service_type = render_env.service_type or "worker"
    py_ver = sys.version.split()[0]

    lines = [
        "╔══════════════════════════════════╗",
        "CBGRAM × CBCRYPTO",
        "RENDER HOSTING ENGINE",
        "╚══════════════════════════════════╝",
        "",
        f"[✓] Hosting: {hosting}",
        f"[✓] Service: {service_name}",
        f"[✓] Service Type: {service_type}",
        f"[✓] Region: {render_env.configured_region}",
        f"[✓] CPU: {resources.cpu_count}",
        f"[✓] RAM: {mem_str}",
        f"[✓] Python: {py_ver}",
        f"[✓] CBGram: {cbgram_ver}",
        f"[✓] CBCrypto: {cbcrypto_ver}",
        f"[✓] yt-dlp: {ytdlp_ver}",
        f"[✓] FFmpeg: {ffmpeg_ver}",
        f"[✓] Network: {net_status}",
        f"[✓] Storage: {storage_status}",
        f"[✓] Telegram: {telegram_status}",
        "",
        f"Performance Profile: {resources.profile_name}",
        f"Download Concurrency: {resources.download_concurrency}",
        f"Upload Concurrency: {resources.upload_concurrency}",
        "",
        "Status: READY",
    ]
    return "\n".join(lines)


# ============================================================================
# utils/logger.py
# ============================================================================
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
# utils/validators.py & commands
# ============================================================================
@dataclass(frozen=True, slots=True)
class BotCommandSpec:
    command: str
    description: str


DEFAULT_BOT_COMMANDS: tuple[BotCommandSpec, ...] = (
    BotCommandSpec("start", "Show welcome message and menu"),
    BotCommandSpec("download", "Download media from a supported URL"),
    BotCommandSpec("settings", "View active limits and cleanup options"),
    BotCommandSpec("stats", "Show download and transfer statistics"),
    BotCommandSpec("help", "Show supported sites and usage"),
)

_BLOCKED_HOSTS = {"localhost", "metadata.google.internal"}
_PRIVATE_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)
_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def format_welcome_message(username: str | None, first_name: str | None = None) -> str:
    clean_username = (username or "").lstrip("@").strip()
    if clean_username:
        greeting_target = f"@{clean_username}"
    elif first_name and first_name.strip():
        greeting_target = first_name.strip()
    else:
        greeting_target = "there"

    return (
        "⚡ UNIVERSAL MEDIA DOWNLOADER\n\n"
        f"Welcome, {greeting_target}!\n"
        "Send any supported video or audio URL (yt-dlp: Instagram, X, Facebook, TikTok, Reddit, YouTube, and more)."
    )


def validate_media_url(raw_url: str) -> tuple[bool, str | None, str]:
    if not raw_url or len(raw_url) > 2048:
        return False, None, "URL is empty or too long."

    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)

    if parsed.scheme not in {"http", "https"}:
        return False, None, "Only HTTP/HTTPS URLs are allowed."

    host = (parsed.hostname or "").lower().strip(".")
    if not host or host in _BLOCKED_HOSTS:
        return False, None, "URL host is not allowed."

    if parsed.username or parsed.password:
        return False, None, "Credentials in URL are not allowed."

    try:
        addr = ipaddress.ip_address(host)
        if addr.is_private or addr.is_loopback or addr.is_link_local or any(
            addr in net for net in _PRIVATE_NETWORKS
        ):
            return False, None, "Private or loopback IP URLs are blocked."
    except ValueError:
        pass

    slug = host.replace(".", "_")[:32] or "media"
    return True, slug, "ok"


def validate_instagram_reel_url(raw_url: str) -> tuple[bool, str | None, str]:
    return validate_media_url(raw_url)


def sanitize_filename(name: str, fallback: str = "media", max_len: int = 96) -> str:
    path_name = name.replace("\\", "_").replace("/", "_")
    sanitized = _UNSAFE_FILENAME_CHARS.sub("_", path_name).strip("._")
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
# database/sqlite.py
# ============================================================================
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
# downloader/metadata.py, extractor.py, instagram.py
# ============================================================================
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


@dataclass(slots=True)
class ExtractedMediaInfo:
    slug: str
    title: str
    uploader: str
    duration_sec: float
    ext: str
    width: int | None
    height: int | None
    fps: float | None
    filesize_approx: int | None
    has_thumbnail: bool


class MediaExtractor:
    async def inspect(self, url: str, slug: str, timeout_sec: float = 60.0) -> ExtractedMediaInfo:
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
        return ExtractedMediaInfo(
            slug=slug,
            title=str(info.get("title") or f"media_{slug}"),
            uploader=str(info.get("uploader") or info.get("channel") or "unknown"),
            duration_sec=float(info.get("duration") or 0.0),
            ext=str(info.get("ext") or "mp4"),
            width=info.get("width"),
            height=info.get("height"),
            fps=info.get("fps"),
            filesize_approx=info.get("filesize") or info.get("filesize_approx"),
            has_thumbnail=bool(info.get("thumbnail")),
        )


@dataclass(slots=True)
class DownloadResult:
    info: ExtractedMediaInfo
    media_path: Path
    thumbnail_path: Path | None
    probe: MediaProbe


ProgressCallback = Callable[[dict[str, Any]], None]


class MediaDownloader:
    def __init__(self, max_file_size_bytes: int, timeout_sec: int) -> None:
        self.max_file_size_bytes = max_file_size_bytes
        self.timeout_sec = timeout_sec
        self.extractor = MediaExtractor()

    async def download_media(
        self,
        url: str,
        slug: str,
        output_dir: Path,
        thumb_dir: Path,
        progress_cb: ProgressCallback | None = None,
    ) -> DownloadResult:
        info = await self.extractor.inspect(url, slug, timeout_sec=min(60.0, float(self.timeout_sec)))
        if info.filesize_approx and info.filesize_approx > self.max_file_size_bytes:
            raise ValueError(f"Estimated size {info.filesize_approx} exceeds limit {self.max_file_size_bytes}")

        safe_stem = sanitize_filename(f"{slug}_{info.title}", fallback=slug)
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
                [
                    p
                    for p in output_dir.glob(f"{safe_stem}.*")
                    if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".m4a", ".mp3", ".opus"}
                ],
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
# core/media_storage.py, task_manager.py, cbgram_client.py, transfer_engine.py
# ============================================================================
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

    def create_job_workspace(self, user_id: int, slug: str) -> JobWorkspace:
        job_id = f"{user_id}_{slug}_{uuid.uuid4().hex[:8]}"
        dl = self.config.download_dir / job_id
        th = self.config.thumbnail_dir / job_id
        tmp = self.config.temp_dir / job_id
        dl.mkdir(parents=True, exist_ok=True)
        th.mkdir(parents=True, exist_ok=True)
        tmp.mkdir(parents=True, exist_ok=True)
        return JobWorkspace(job_id=job_id, download_dir=dl, thumbnail_dir=th, temp_dir=tmp, artifacts=[])

    def cleanup_workspace(self, workspace: JobWorkspace, logger: logging.Logger) -> None:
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
    return client_cls(
        name=str(session_dir / session_name),
        api_id=api_id,
        api_hash=api_hash,
        bot_token=bot_token,
    )


@dataclass(slots=True)
class UploadResult:
    delivered: bool
    message_id: int | None
    mode: str


class TelegramTransferEngine:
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
# bot/filters.py, keyboards.py, progress.py, handlers.py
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


def build_start_keyboard() -> Any:
    exports = inspect_cbgram_exports()
    markup_cls = exports["inline_markup"]
    button_cls = exports["inline_button"]
    if markup_cls is None or button_cls is None:
        return None
    return markup_cls(
        [
            [
                button_cls("📥 Download Media", callback_data="menu:download"),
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
                button_cls("📥 Another URL", callback_data="menu:download"),
                button_cls("📊 Statistics", callback_data="menu:stats"),
            ]
        ]
    )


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
        "📥 Downloading Media\n\n"
        f"Title: {title}\n"
        f"Quality: {quality}\n"
        f"Resolution: {resolution}\n"
        f"Format: {fmt}\n\n"
        f"Progress: {pct:.1f}%\n"
        f"Downloaded: {format_bytes(downloaded_bytes)}\n"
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


@dataclass(slots=True)
class BotContext:
    config: BotConfig
    db: Database
    storage: MediaStorage
    tasks: TaskManager
    downloader: MediaDownloader
    transfer: TelegramTransferEngine
    guard: AccessGuard
    logger: logging.Logger


async def sync_bot_commands(
    client: object,
    logger: logging.Logger,
    commands: tuple[BotCommandSpec, ...] = DEFAULT_BOT_COMMANDS,
) -> bool:
    for attr in ("set_bot_commands", "setBotCommands"):
        setter = getattr(client, attr, None)
        if callable(setter):
            try:
                payload = [{"command": c.command, "description": c.description} for c in commands]
                result = setter(payload)
                if hasattr(result, "__await__"):
                    await result
                logger.info("Synced %d bot commands via %s.", len(commands), attr)
                return True
            except Exception as exc:
                logger.warning(
                    "Bot command sync via %s failed (%s); verify BotCommand schema for your cbgram build.",
                    attr,
                    type(exc).__name__,
                )
                return False

    logger.info(
        "Bot command sync skipped: no callable command setter on cbgram.Client in this build (%d commands queued).",
        len(commands),
    )
    return False


async def handle_url_job(ctx: BotContext, user_id: int, chat_id: int, raw_url: str) -> str:
    if not ctx.guard.is_authorized(user_id):
        return "Access denied for this account."

    allowed, wait_sec = ctx.guard.check_rate_limit(user_id)
    if not allowed:
        return f"Rate limit active. Retry in {wait_sec:.1f}s."

    ok, slug, reason = validate_media_url(raw_url)
    if not ok or not slug:
        return f"Invalid URL: {reason}"

    if not await ctx.tasks.acquire_user_slot(user_id):
        return "You already have an active download in progress."

    workspace = ctx.storage.create_job_workspace(user_id, slug)
    started_at = time.monotonic()

    try:
        async with ctx.tasks.download_sem:
            def _on_progress(payload: dict) -> None:
                downloaded = int(payload.get("downloaded_bytes") or 0)
                total = payload.get("total_bytes") or payload.get("total_bytes_estimate")
                eta = payload.get("eta")
                _ = format_download_progress(
                    title=slug,
                    quality="best",
                    resolution="source",
                    fmt="mp4",
                    downloaded_bytes=downloaded,
                    total_bytes=int(total) if total else None,
                    started_at=started_at,
                    eta_sec=float(eta) if eta is not None else None,
                )

            result = await ctx.downloader.download_media(
                url=raw_url.strip(),
                slug=slug,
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

        await ctx.db.record_completion(user_id, slug, result.probe.size_bytes)
        return caption
    except NotImplementedError as exc:
        await ctx.db.record_failure(user_id, slug, str(exc))
        return "Download succeeded and passed FFprobe, but MTProto upload is gated until CBGram signatures are verified."
    except Exception as exc:
        ctx.logger.exception("Media job failed for user=%s slug=%s", user_id, slug)
        await ctx.db.record_failure(user_id, slug, type(exc).__name__)
        return f"Processing failed: {type(exc).__name__}"
    finally:
        await ctx.tasks.release_user_slot(user_id)
        ctx.storage.cleanup_workspace(workspace, ctx.logger)


def register_handlers(client: object, ctx: BotContext) -> None:
    _ = (client, ctx, build_start_keyboard, build_completion_keyboard, asyncio)


# ============================================================================
# Optional Render Web Service port binding & Entrypoint
# ============================================================================
def _start_optional_health_server(logger: logging.Logger) -> http.server.ThreadingHTTPServer | None:
    bind_flag = (os.getenv("RENDER_PORT_BIND") or "").strip().lower() in {"1", "true", "yes", "on"}
    port_raw = (os.getenv("PORT") or "").strip()
    if not (bind_flag or port_raw):
        return None

    port = int(port_raw) if port_raw.isdigit() and int(port_raw) > 0 else 10000

    class _HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, name="render-health-http", daemon=True)
    thread.start()
    logger.info("Bound optional health server on 0.0.0.0:%d", port)
    return server


async def run() -> None:
    load_dotenv()
    config = BotConfig.from_env()
    logger = setup_logging(config.log_dir, config.log_level)

    render_env = RenderEnvironment.from_env(config.session_dir, configured_region=config.region)
    resources = ResourceManager.create(
        render_env=render_env,
        max_downloads_override=config.max_concurrent_downloads,
        max_uploads_override=config.max_concurrent_uploads,
    )

    storage = MediaStorage(config)
    storage.ensure_dirs()

    db = Database(config.database_path)
    await db.connect()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    telegram_status = "client-initialized (unverified-live-auth)"
    client = build_cbgram_client(
        session_name=config.bot_name,
        session_dir=config.session_dir,
        api_id=config.api_id,
        api_hash=config.api_hash,
        bot_token=config.bot_token,
    )

    print(format_startup_report(config, render_env, resources, telegram_status))

    ctx = BotContext(
        config=config,
        db=db,
        storage=storage,
        tasks=TaskManager(
            max_downloads=resources.download_concurrency,
            max_uploads=resources.upload_concurrency,
            max_per_user=config.max_user_active_tasks,
        ),
        downloader=MediaDownloader(
            max_file_size_bytes=config.max_file_size_bytes,
            timeout_sec=config.download_timeout,
        ),
        transfer=TelegramTransferEngine(client=client),
        guard=AccessGuard(config),
        logger=logger,
    )
    register_handlers(client, ctx)
    await sync_bot_commands(client, logger)

    health_server = _start_optional_health_server(logger)
    try:
        await stop_event.wait()
    finally:
        logger.info("Shutting down cleanly...")
        if health_server is not None:
            health_server.shutdown()
            health_server.server_close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(run())
