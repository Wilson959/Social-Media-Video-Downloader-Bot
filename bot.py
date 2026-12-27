from __future__ import annotations

import argparse
import asyncio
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
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import aiosqlite
import yt_dlp
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Logging & Secret Redaction
# ---------------------------------------------------------------------------

_SECRET_PATTERNS = [
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)(bot_token|api_hash|cookie|session)[\"']?\s*[:=]\s*[\"']?[^\s\"']+"),
]


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        for pat in _SECRET_PATTERNS:
            msg = pat.sub("[REDACTED]", msg)
        return msg


def setup_logging(log_dir: Path, level: str = "INFO") -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("reels_bot")
    logger.setLevel(getattr(logging, level, logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    fmt = RedactingFormatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    fh = logging.FileHandler(log_dir / "bot.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


# ---------------------------------------------------------------------------
# Configuration & Resource Management
# ---------------------------------------------------------------------------

_ALLOWED_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
_REEL_PATH_RE = re.compile(r"^/(?:reels?|p|tv)/([A-Za-z0-9_-]{5,32})/?$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _parse_id_set(raw: str | None) -> set[int]:
    if not raw:
        return set()
    return {int(p.strip()) for p in raw.split(",") if p.strip().lstrip("-").isdigit()}


@dataclass(slots=True)
class ResourceProfile:
    name: str
    cpu_count: int
    memory_mb: int | None
    download_concurrency: int
    upload_concurrency: int
    notes: list[str] = field(default_factory=list)


class ResourceManager:
    def __init__(self, max_downloads: int, max_uploads: int, min_free_disk_mb: int) -> None:
        self.max_downloads = max(1, max_downloads)
        self.max_uploads = max(1, max_uploads)
        self.min_free_disk_mb = max(256, min_free_disk_mb)

    @staticmethod
    def detect_cpu_count() -> int:
        env_cpu = os.getenv("RENDER_CPU_COUNT")
        if env_cpu and env_cpu.isdigit():
            return max(1, int(env_cpu))
        return os.cpu_count() or 1

    @staticmethod
    def detect_memory_mb() -> int | None:
        for path in (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")):
            if path.exists():
                raw = path.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    val = int(raw)
                    if val < (1 << 60):
                        return val // (1024 * 1024)
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
        return None

    @staticmethod
    def disk_stats(path: Path) -> dict[str, int]:
        target = path if path.exists() else path.parent
        usage = shutil.disk_usage(target)
        return {
            "total_mb": usage.total // (1024 * 1024),
            "used_mb": usage.used // (1024 * 1024),
            "free_mb": usage.free // (1024 * 1024),
        }

    def has_enough_disk(self, path: Path, required_extra_mb: int = 0) -> bool:
        return self.disk_stats(path)["free_mb"] >= (self.min_free_disk_mb + required_extra_mb)

    def build_profile(self) -> ResourceProfile:
        cpu = self.detect_cpu_count()
        mem_mb = self.detect_memory_mb()
        notes: list[str] = []
        if mem_mb is not None and mem_mb < 1024:
            profile, dl, ul = "LOW_MEMORY", 1, 1
            notes.append("Clamped concurrency to 1/1 (<1GB RAM).")
        elif mem_mb is not None and mem_mb < 4096:
            profile = "MEDIUM_MEMORY"
            dl = min(self.max_downloads, max(1, cpu))
            ul = min(self.max_uploads, max(1, cpu))
        elif mem_mb is not None:
            profile, dl, ul = "HIGH_MEMORY", self.max_downloads, self.max_uploads
        else:
            profile, dl, ul = "UNKNOWN_MEMORY_CONSERVATIVE", 1, 1
            notes.append("Memory undetectable; clamped to 1/1.")
        return ResourceProfile(profile, cpu, mem_mb, dl, ul, notes)


@dataclass(slots=True)
class Config:
    bot_token: str
    api_id: int
    api_hash: str
    bot_name: str
    admin_ids: set[int]
    allowed_user_ids: set[int]
    download_dir: Path
    thumbnail_dir: Path
    temp_dir: Path
    session_dir: Path
    database_path: Path
    log_dir: Path
    max_file_size_mb: int
    min_free_disk_mb: int
    max_concurrent_downloads: int
    max_concurrent_uploads: int
    max_tasks_per_user: int
    user_rate_limit_seconds: int
    download_timeout: int
    upload_timeout: int
    ytdlp_socket_timeout: int
    keep_files: bool
    auto_cleanup: bool
    cbgram_rust_core: bool
    cbgram_uvloop: bool
    cbcrypto_debug: bool
    log_level: str
    render_is_render: bool
    render_service_id: str
    render_service_name: str
    render_service_type: str
    render_instance_id: str
    render_region: str

    @classmethod
    def from_env(cls) -> Config:
        bot_token = os.getenv("BOT_TOKEN", "").strip()
        api_hash = os.getenv("API_HASH", "").strip()
        raw_api_id = os.getenv("API_ID", "").strip()
        if not bot_token or not api_hash or not raw_api_id.isdigit():
            raise ValueError("BOT_TOKEN, API_HASH, and integer API_ID are required.")

        return cls(
            bot_token=bot_token,
            api_id=int(raw_api_id),
            api_hash=api_hash,
            bot_name=os.getenv("BOT_NAME", "Instagram_Reels_Bot").strip() or "Instagram_Reels_Bot",
            admin_ids=_parse_id_set(os.getenv("ADMIN_IDS")),
            allowed_user_ids=_parse_id_set(os.getenv("ALLOWED_USER_IDS")),
            download_dir=Path(os.getenv("DOWNLOAD_DIR", "/app/data/downloads")),
            thumbnail_dir=Path(os.getenv("THUMBNAIL_DIR", "/app/data/thumbnails")),
            temp_dir=Path(os.getenv("TEMP_DIR", "/app/data/temp")),
            session_dir=Path(os.getenv("SESSION_DIR", "/app/data/sessions")),
            database_path=Path(os.getenv("DATABASE_PATH", "/app/data/database/bot.db")),
            log_dir=Path(os.getenv("LOG_DIR", "/app/data/logs")),
            max_file_size_mb=int(os.getenv("MAX_FILE_SIZE_MB", "1900")),
            min_free_disk_mb=int(os.getenv("MIN_FREE_DISK_MB", "1024")),
            max_concurrent_downloads=int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2")),
            max_concurrent_uploads=int(os.getenv("MAX_CONCURRENT_UPLOADS", "2")),
            max_tasks_per_user=int(os.getenv("MAX_TASKS_PER_USER", "2")),
            user_rate_limit_seconds=int(os.getenv("USER_RATE_LIMIT_SECONDS", "10")),
            download_timeout=int(os.getenv("DOWNLOAD_TIMEOUT", "600")),
            upload_timeout=int(os.getenv("UPLOAD_TIMEOUT", "1800")),
            ytdlp_socket_timeout=int(os.getenv("YTDLP_SOCKET_TIMEOUT", "30")),
            keep_files=os.getenv("KEEP_FILES", "false").lower() in {"1", "true", "yes"},
            auto_cleanup=os.getenv("AUTO_CLEANUP", "true").lower() in {"1", "true", "yes"},
            cbgram_rust_core=os.getenv("CBGRAM_RUST_CORE", "1") == "1",
            cbgram_uvloop=os.getenv("CBGRAM_UVLOOP", "0") == "1",
            cbcrypto_debug=os.getenv("CBCRYPTO_DEBUG", "0") == "1",
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            render_is_render=os.getenv("RENDER", "").lower() == "true",
            render_service_id=os.getenv("RENDER_SERVICE_ID", "unknown"),
            render_service_name=os.getenv("RENDER_SERVICE_NAME", "local"),
            render_service_type=os.getenv("RENDER_SERVICE_TYPE", "worker"),
            render_instance_id=os.getenv("RENDER_INSTANCE_ID", "local"),
            render_region=os.getenv("RENDER_REGION", "singapore"),
        )

    def ensure_directories(self) -> None:
        for d in (self.download_dir, self.thumbnail_dir, self.temp_dir, self.session_dir, self.database_path.parent, self.log_dir):
            d.mkdir(parents=True, exist_ok=True)

    def host_report(self, profile: ResourceProfile, telegram_status: str) -> str:
        disk = ResourceManager.disk_stats(self.download_dir)
        try:
            cbgram_ver = pkg_version("cbgram")
        except Exception:
            cbgram_ver = "unavailable"
        try:
            ytdlp_ver = pkg_version("yt-dlp")
        except Exception:
            ytdlp_ver = "unavailable"
        try:
            crypto_mod = importlib.import_module("cbcrypto")
            crypto_status = f"available ({getattr(crypto_mod, '__version__', 'installed')})"
        except Exception as exc:
            crypto_status = f"unavailable ({type(exc).__name__})"
        ffmpeg_status = "installed" if shutil.which("ffmpeg") else "missing"
        hosting = "Render" if self.render_is_render else f"{platform.system()} ({platform.machine()})"
        mem_str = f"{profile.memory_mb} MB" if profile.memory_mb is not None else "undetected"

        lines = [
            "╔══════════════════════════════════╗",
            "CBGRAM × CBCRYPTO",
            "RENDER HOSTING ENGINE",
            "╚══════════════════════════════════╝",
            f"[✓] Hosting: {hosting}",
            f"[✓] Service: {self.render_service_name} ({self.render_service_id})",
            f"[✓] Service Type: {self.render_service_type}",
            f"[✓] Region: {self.render_region}",
            f"[✓] CPU: {profile.cpu_count}",
            f"[✓] RAM: {mem_str}",
            f"[✓] Python: {sys.version.split()[0]} ({platform.machine()})",
            f"[✓] CBGram: {cbgram_ver}",
            f"[✓] CBCrypto: {crypto_status}",
            f"[✓] yt-dlp: {ytdlp_ver}",
            f"[✓] FFmpeg: {ffmpeg_status}",
            f"[✓] Storage: {disk['free_mb']} MB free / {disk['total_mb']} MB total",
            f"[✓] Telegram: {telegram_status}",
            f"Performance Profile: {profile.name}",
            f"Download Concurrency: {profile.download_concurrency}",
            f"Upload Concurrency: {profile.upload_concurrency}",
            "Status: READY",
        ]
        if self.render_is_render and not str(self.download_dir).startswith("/app/data"):
            lines.append("[!] Warning: Verify /app/data is mounted on a Render Persistent Disk.")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Validators & Cleanup
# ---------------------------------------------------------------------------

def extract_instagram_url(text: str) -> str | None:
    for token in (text or "").strip().split():
        if token.startswith(("http://", "https://")) and "instagram.com" in token:
            return token.strip("<>()[]")
    return None


def is_private_or_loopback_ip(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
        return any((addr.is_private, addr.is_loopback, addr.is_link_local, addr.is_multicast, addr.is_reserved, addr.is_unspecified))
    except ValueError:
        return False


def validate_instagram_reel_url(url: str, resolve_dns: bool = False) -> tuple[bool, str]:
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        return False, "Only HTTPS Instagram URLs are allowed."
    if parsed.username or parsed.password:
        return False, "Credentials in URLs are not allowed."
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_HOSTS or is_private_or_loopback_ip(host):
        return False, "URL host is blocked by allowlist/SSRF policy."
    if not _REEL_PATH_RE.match(parsed.path or ""):
        return False, "Expected https://www.instagram.com/reel/VIDEO_ID/."
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            if any(is_private_or_loopback_ip(info[4][0]) for info in infos):
                return False, "Resolved IP is blocked by SSRF policy."
        except OSError:
            return False, "Unable to resolve Instagram host."
    return True, "OK"


def sanitize_filename(name: str, fallback: str = "reel", max_len: int = 80) -> str:
    base = name.replace("\\", "/").split("/")[-1]
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._") or fallback
    return cleaned[:max_len]


async def safe_remove_file(path: Path | None, protected_dirs: tuple[Path, ...]) -> bool:
    if path is None:
        return False
    try:
        resolved = path.resolve()
        for protected in protected_dirs:
            p_resolved = protected.resolve()
            if resolved == p_resolved or p_resolved in resolved.parents:
                return False
        if resolved.exists() and resolved.is_file():
            resolved.unlink()
            return True
    except OSError:
        pass
    return False


# ---------------------------------------------------------------------------
# SQLite State Store
# ---------------------------------------------------------------------------

class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "user_id INTEGER PRIMARY KEY, prefer_document INTEGER NOT NULL DEFAULT 0, "
            "downloads_count INTEGER NOT NULL DEFAULT 0, bytes_transferred INTEGER NOT NULL DEFAULT 0, "
            "last_request_ts REAL NOT NULL DEFAULT 0);"
        )
        await self._conn.execute(
            "CREATE TABLE IF NOT EXISTS jobs ("
            "job_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, url TEXT NOT NULL, "
            "status TEXT NOT NULL, title TEXT, resolution TEXT, file_size INTEGER DEFAULT 0, "
            "error TEXT, created_at REAL NOT NULL);"
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def get_user_settings(self, user_id: int) -> dict[str, int | float]:
        assert self._conn is not None
        await self._conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?);", (user_id,))
        await self._conn.commit()
        async with self._conn.execute(
            "SELECT prefer_document, downloads_count, bytes_transferred, last_request_ts FROM users WHERE user_id = ?;",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return {"prefer_document": 0, "downloads_count": 0, "bytes_transferred": 0, "last_request_ts": 0.0}
        return {"prefer_document": int(row[0]), "downloads_count": int(row[1]), "bytes_transferred": int(row[2]), "last_request_ts": float(row[3])}

    async def toggle_prefer_document(self, user_id: int) -> bool:
        assert self._conn is not None
        s = await self.get_user_settings(user_id)
        new_val = 0 if s["prefer_document"] else 1
        await self._conn.execute("UPDATE users SET prefer_document = ? WHERE user_id = ?;", (new_val, user_id))
        await self._conn.commit()
        return bool(new_val)

    async def update_last_request(self, user_id: int, ts: float) -> None:
        assert self._conn is not None
        await self._conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?);", (user_id,))
        await self._conn.execute("UPDATE users SET last_request_ts = ? WHERE user_id = ?;", (ts, user_id))
        await self._conn.commit()

    async def record_job_start(self, job_id: str, user_id: int, url: str, created_at: float) -> None:
        assert self._conn is not None
        await self._conn.execute(
            "INSERT OR REPLACE INTO jobs (job_id, user_id, url, status, created_at) VALUES (?, ?, ?, 'queued', ?);",
            (job_id, user_id, url, created_at),
        )
        await self._conn.commit()

    async def record_job_done(self, job_id: str, user_id: int, status: str, title: str | None, resolution: str | None, file_size: int, error: str | None = None) -> None:
        assert self._conn is not None
        await self._conn.execute(
            "UPDATE jobs SET status = ?, title = ?, resolution = ?, file_size = ?, error = ? WHERE job_id = ?;",
            (status, title, resolution, file_size, error, job_id),
        )
        if status == "completed":
            await self._conn.execute(
                "UPDATE users SET downloads_count = downloads_count + 1, bytes_transferred = bytes_transferred + ? WHERE user_id = ?;",
                (file_size, user_id),
            )
        await self._conn.commit()

    async def get_stats(self) -> dict[str, int]:
        assert self._conn is not None
        async with self._conn.execute("SELECT COUNT(*), COALESCE(SUM(downloads_count), 0), COALESCE(SUM(bytes_transferred), 0) FROM users;") as cur:
            row = await cur.fetchone()
        return {"users": int(row[0] or 0), "downloads": int(row[1] or 0), "bytes": int(row[2] or 0)}


# ---------------------------------------------------------------------------
# Media Storage, Metadata & yt-dlp Downloader
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class JobWorkspace:
    job_id: str
    video_path: Path
    thumb_path: Path
    temp_prefix: Path


@dataclass(slots=True)
class MediaMetadata:
    title: str = "Instagram Reel"
    uploader: str = "unknown"
    width: int = 0
    height: int = 0
    duration: float = 0.0
    fps: float = 0.0
    vcodec: str = "unknown"
    acodec: str = "none"
    container: str = "mp4"
    file_size: int = 0
    compatible_video: bool = True

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}" if (self.width and self.height) else "unknown"


async def inspect_with_ffprobe(file_path: Path, timeout: int = 30) -> MediaMetadata:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(file_path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    meta = MediaMetadata(file_size=file_path.stat().st_size if file_path.exists() else 0)
    if proc.returncode != 0 or not stdout:
        meta.compatible_video = False
        return meta
    data = json.loads(stdout.decode("utf-8", errors="replace"))
    for s in data.get("streams", []):
        ct = s.get("codec_type")
        if ct == "video" and meta.vcodec == "unknown":
            meta.vcodec = s.get("codec_name", "unknown")
            meta.width = int(s.get("width") or 0)
            meta.height = int(s.get("height") or 0)
            r_fps = s.get("r_frame_rate", "0/1")
            if "/" in r_fps:
                n, d = r_fps.split("/", 1)
                if d.isdigit() and int(d) > 0:
                    meta.fps = round(int(n) / int(d), 2)
        elif ct == "audio" and meta.acodec == "none":
            meta.acodec = s.get("codec_name", "unknown")
    fmt = data.get("format", {})
    meta.duration = float(fmt.get("duration") or 0.0)
    meta.container = (fmt.get("format_name") or "mp4").split(",")[0]
    meta.compatible_video = meta.vcodec in {"h264", "hevc"} and meta.container in {"mp4", "mov"}
    return meta


@dataclass(slots=True)
class DownloadResult:
    file_path: Path
    thumb_path: Path | None
    metadata: MediaMetadata


class InstagramDownloader:
    def __init__(self, config: Config) -> None:
        self.config = config

    async def download_reel(self, url: str, workspace: JobWorkspace, progress_hook: Callable[[dict[str, Any]], None] | None = None) -> DownloadResult:
        def _extract() -> dict[str, Any]:
            with yt_dlp.YoutubeDL({"skip_download": True, "quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": self.config.ytdlp_socket_timeout}) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    raise RuntimeError("No media metadata returned.")
                return info

        info = await asyncio.to_thread(_extract)
        max_bytes = self.config.max_file_size_mb * 1024 * 1024
        approx = int(info.get("filesize") or info.get("filesize_approx") or 0)
        if approx > max_bytes:
            raise ValueError(f"Media exceeds MAX_FILE_SIZE_MB ({self.config.max_file_size_mb} MB).")

        opts: dict[str, Any] = {
            "format": "bestvideo*+bestaudio/best",
            "merge_output_format": "mp4",
            "outtmpl": str(workspace.temp_prefix) + ".%(ext)s",
            "writethumbnail": True,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": self.config.ytdlp_socket_timeout,
            "postprocessors": [{"key": "FFmpegThumbnailsConvertor", "format": "jpg"}],
        }
        if progress_hook:
            opts["progress_hooks"] = [progress_hook]

        async with asyncio.timeout(self.config.download_timeout):
            await asyncio.to_thread(lambda: yt_dlp.YoutubeDL(opts).download([url]))

        candidates = [p for p in workspace.temp_prefix.parent.glob(f"{workspace.job_id}*") if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}]
        if not candidates:
            raise FileNotFoundError("Downloaded media file not found.")
        downloaded = max(candidates, key=lambda p: p.stat().st_size)
        if downloaded.stat().st_size > max_bytes:
            raise ValueError(f"Downloaded file exceeds MAX_FILE_SIZE_MB ({self.config.max_file_size_mb} MB).")

        workspace.video_path.parent.mkdir(parents=True, exist_ok=True)
        downloaded.replace(workspace.video_path)

        thumb: Path | None = None
        for ext in (".jpg", ".jpeg", ".webp", ".png"):
            cand = workspace.temp_prefix.with_suffix(ext)
            if cand.exists() and cand.stat().st_size > 0:
                cand.replace(workspace.thumb_path)
                thumb = workspace.thumb_path
                break

        meta = await inspect_with_ffprobe(workspace.video_path)
        meta.title = str(info.get("title") or info.get("id") or "Instagram Reel")
        meta.uploader = str(info.get("uploader") or info.get("channel") or "unknown")
        return DownloadResult(workspace.video_path, thumb, meta)


# ---------------------------------------------------------------------------
# CBGram Transfer Engine & Task Manager
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class TaskManager:
    download_concurrency: int
    upload_concurrency: int
    max_tasks_per_user: int

    def __post_init__(self) -> None:
        self._dl_sem = asyncio.Semaphore(max(1, self.download_concurrency))
        self._ul_sem = asyncio.Semaphore(max(1, self.upload_concurrency))
        self._user_active: dict[int, int] = defaultdict(int)
        self._lock = asyncio.Lock()

    async def acquire_user_slot(self, user_id: int) -> bool:
        async with self._lock:
            if self._user_active[user_id] >= self.max_tasks_per_user:
                return False
            self._user_active[user_id] += 1
            return True

    async def release_user_slot(self, user_id: int) -> None:
        async with self._lock:
            self._user_active[user_id] = max(0, self._user_active[user_id] - 1)

    async def run_download(self, coro_factory: Callable[[], Awaitable]):
        async with self._dl_sem:
            return await coro_factory()

    async def run_upload(self, coro_factory: Callable[[], Awaitable]):
        async with self._ul_sem:
            return await coro_factory()


class TelegramTransferEngine:
    def __init__(self, client: Any, config: Config) -> None:
        self.client = client
        self.config = config

    async def send_reel(self, chat_id: int, video_path: Path, thumb_path: Path | None, metadata: MediaMetadata, caption: str, prefer_document: bool = False, progress_cb: Callable[[int, int], Any] | None = None) -> tuple[bool, str | None]:
        if not video_path.exists() or video_path.stat().st_size == 0:
            return False, "Downloaded file is missing or empty."
        use_doc = prefer_document or not metadata.compatible_video
        for attempt in range(1, 5):
            try:
                async with asyncio.timeout(self.config.upload_timeout):
                    method = getattr(self.client, "send_document" if use_doc else "send_video", None)
                    if not callable(method):
                        return False, "CBGram upload method missing in installed wheel."
                    kwargs: dict[str, Any] = {"chat_id": chat_id, "caption": caption}
                    kwargs["document" if use_doc else "video"] = str(video_path)
                    if not use_doc:
                        kwargs.update({"duration": int(metadata.duration or 0), "width": int(metadata.width or 0), "height": int(metadata.height or 0), "supports_streaming": True})
                    if thumb_path and thumb_path.exists():
                        kwargs["thumb"] = str(thumb_path)
                    if progress_cb:
                        kwargs["progress"] = progress_cb
                    await method(**kwargs)
                    return True, None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                flood = getattr(exc, "value", None) or getattr(exc, "seconds", None)
                if "FLOOD" in type(exc).__name__.upper() and isinstance(flood, (int, float)):
                    await asyncio.sleep(min(int(flood) + 2, 120))
                    continue
                if not use_doc and attempt == 1:
                    use_doc = True
                    continue
                if attempt == 4:
                    return False, f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(2 * attempt)
        return False, "Upload retries exhausted."


# ---------------------------------------------------------------------------
# UI Helpers & Main Bot Orchestrator
# ---------------------------------------------------------------------------

def format_bytes(n: int) -> str:
    val = float(max(0, n))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def format_eta(sec: float | None) -> str:
    if sec is None or sec < 0 or sec == float("inf"):
        return "calculating"
    m, s = divmod(int(sec), 60)
    return f"{m}m {s:02d}s" if m else f"{s}s"


class ProgressTracker:
    def __init__(self, min_interval: float = 2.5) -> None:
        self.min_interval = min_interval
        self.last_edit = 0.0
        self.start = time.monotonic()

    def should_update(self, current: int, total: int) -> bool:
        now = time.monotonic()
        if current >= total > 0 or (now - self.last_edit) >= self.min_interval:
            self.last_edit = now
            return True
        return False

    def speed_bps(self, current: int) -> float:
        return current / max(0.2, time.monotonic() - self.start)


def build_cbgram_client(config: Config) -> Any:
    os.environ["CBGRAM_RUST_CORE"] = "1" if config.cbgram_rust_core else "0"
    os.environ["CBGRAM_UVLOOP"] = "1" if config.cbgram_uvloop else "0"
    os.environ["CBCRYPTO_DEBUG"] = "1" if config.cbcrypto_debug else "0"
    cbgram = importlib.import_module("cbgram")
    client_cls = getattr(cbgram, "Client", None)
    if client_cls is None:
        raise RuntimeError("cbgram.Client not found.")
    return client_cls(
        name=str(config.session_dir / config.bot_name),
        api_id=config.api_id,
        api_hash=config.api_hash,
        bot_token=config.bot_token,
    )


def verify_cbgram_runtime() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in ("cbgram", "cbcrypto"):
        try:
            mod = importlib.import_module(name)
            out[name] = {"installed": True, "version": getattr(mod, "__version__", "unknown"), "exports": [a for a in dir(mod) if not a.startswith("_")][:40]}
        except Exception as exc:
            out[name] = {"installed": False, "error": f"{type(exc).__name__}: {exc}"}
    return out


async def run_bot() -> None:
    config = Config.from_env()
    config.ensure_directories()
    logger = setup_logging(config.log_dir, config.log_level)

    res_mgr = ResourceManager(config.max_concurrent_downloads, config.max_concurrent_uploads, config.min_free_disk_mb)
    profile = res_mgr.build_profile()
    db = Database(config.database_path)
    await db.connect()

    client = build_cbgram_client(config)
    storage_protected = (config.session_dir, config.database_path.parent)
    downloader = InstagramDownloader(config)
    transfer = TelegramTransferEngine(client, config)
    tasks = TaskManager(profile.download_concurrency, profile.upload_concurrency, config.max_tasks_per_user)

    async def _safe_edit(msg: Any, text: str) -> None:
        try:
            await msg.edit_text(text)
        except Exception:
            pass

    async def _process_job(message: Any, user_id: int, url: str, prefer_doc: bool) -> None:
        job_id = uuid.uuid4().hex[:12]
        ws = JobWorkspace(
            job_id=job_id,
            video_path=config.download_dir / f"reel_{job_id}.mp4",
            thumb_path=config.thumbnail_dir / f"reel_{job_id}.jpg",
            temp_prefix=config.temp_dir / job_id,
        )
        await db.record_job_start(job_id, user_id, url, time.time())
        status_msg = await message.reply("🔎 Inspecting Instagram Reel...")
        dl_tracker = ProgressTracker()
        loop = asyncio.get_running_loop()

        def _hook(d: dict[str, Any]) -> None:
            if d.get("status") != "downloading":
                return
            dl = int(d.get("downloaded_bytes") or 0)
            tot = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
            spd = float(d.get("speed") or 0.0)
            if dl_tracker.should_update(dl, tot):
                txt = (
                    f"📥 Downloading Instagram Reel\n\nTitle: {job_id}\nQuality: source\n"
                    f"Resolution: detecting\nFormat: mp4\n\nProgress: {round(dl / tot * 100, 1) if tot else 0.0}%\n"
                    f"Downloaded: {format_bytes(dl)}\nSpeed: {format_bytes(int(spd))}/s\nETA: {format_eta(d.get('eta'))}"
                )
                asyncio.run_coroutine_threadsafe(_safe_edit(status_msg, txt), loop)

        delivered = False
        try:
            res = await tasks.run_download(lambda: downloader.download_reel(url, ws, _hook))
            ul_tracker = ProgressTracker()

            async def _ul_cb(cur: int, tot: int) -> None:
                if ul_tracker.should_update(cur, tot):
                    spd = ul_tracker.speed_bps(cur)
                    eta = ((tot - cur) / spd) if (tot > cur and spd > 0) else None
                    await _safe_edit(status_msg, f"⚡ Uploading through CBGram\n\nProgress: {round(cur / tot * 100, 1) if tot else 0.0}%\nUploaded: {format_bytes(cur)}\nSpeed: {format_bytes(int(spd))}/s\nETA: {format_eta(eta)}")

            summary = (
                f"✅ DOWNLOAD COMPLETED\n\nFile: {res.file_path.name}\nResolution: {res.metadata.resolution}\n"
                f"Size: {format_bytes(res.metadata.file_size)}\nDuration: {res.metadata.duration:.1f}s\n"
                f"Format: {res.metadata.container} ({res.metadata.vcodec}/{res.metadata.acodec})"
            )
            ok, err = await tasks.run_upload(lambda: transfer.send_reel(message.chat.id, res.file_path, res.thumb_path, res.metadata, summary, prefer_doc, _ul_cb))
            if not ok:
                await _safe_edit(status_msg, f"❌ Upload failed: {err}")
                await db.record_job_done(job_id, user_id, "failed", res.metadata.title, res.metadata.resolution, res.metadata.file_size, err)
                return
            delivered = True
            await _safe_edit(status_msg, summary)
            await db.record_job_done(job_id, user_id, "completed", res.metadata.title, res.metadata.resolution, res.metadata.file_size)
        except Exception as exc:
            logger.exception("Job %s failed", job_id)
            await _safe_edit(status_msg, f"❌ Processing failed: {type(exc).__name__}")
            await db.record_job_done(job_id, user_id, "failed", None, None, 0, f"{type(exc).__name__}: {exc}")
        finally:
            if config.auto_cleanup:
                if not (delivered and config.keep_files):
                    await safe_remove_file(ws.video_path, storage_protected)
                await safe_remove_file(ws.thumb_path, storage_protected)
                for stray in config.temp_dir.glob(f"{job_id}*"):
                    await safe_remove_file(stray, storage_protected)
            await tasks.release_user_slot(user_id)

    async def _on_message(_client: Any, message: Any) -> None:
        user_id = getattr(getattr(message, "from_user", None), "id", None)
        if user_id is None:
            return
        if (config.admin_ids or config.allowed_user_ids) and user_id not in (config.admin_ids | config.allowed_user_ids):
            await message.reply("⛔ Unauthorized.")
            return
        text = (getattr(message, "text", None) or "").strip()
        if text in {"/start", "/menu"}:
            await message.reply("⚡ INSTAGRAM REELS DOWNLOADER\n\nSend an Instagram Reel URL to begin.")
            return
        url = extract_instagram_url(text)
        if not url:
            await message.reply("Send a valid public Instagram Reel URL.")
            return
        valid, reason = validate_instagram_reel_url(url, resolve_dns=True)
        if not valid:
            await message.reply(f"❌ {reason}")
            return
        settings = await db.get_user_settings(user_id)
        now = time.time()
        if now - float(settings["last_request_ts"]) < config.user_rate_limit_seconds:
            await message.reply("⏳ Rate limit active.")
            return
        await db.update_last_request(user_id, now)
        if not res_mgr.has_enough_disk(config.download_dir):
            await message.reply("⚠️ Insufficient disk space.")
            return
        if not await tasks.acquire_user_slot(user_id):
            await message.reply("⚠️ Concurrent task limit reached.")
            return
        asyncio.create_task(_process_job(message, user_id, url, bool(settings["prefer_document"])))

    on_msg = getattr(client, "on_message", None)
    if callable(on_msg):
        on_msg()(_on_message)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    telegram_status = "connected"
    try:
        start_fn = getattr(client, "start", None)
        if callable(start_fn):
            await start_fn()
    except Exception as exc:
        telegram_status = f"failed ({type(exc).__name__})"
        logger.exception("CBGram start failed")
        await db.close()
        raise

    print(config.host_report(profile, telegram_status), flush=True)

    idle_fn: Any = getattr(client, "idle", None)
    if callable(idle_fn):
        idle_task = asyncio.create_task(idle_fn())
        stop_task = asyncio.create_task(stop_event.wait())
        await asyncio.wait({idle_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        idle_task.cancel()
    else:
        await stop_event.wait()

    stop_fn = getattr(client, "stop", None)
    if callable(stop_fn):
        try:
            await stop_fn()
        except Exception:
            logger.exception("CBGram stop failed")
    await db.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-cbgram", action="store_true")
    args = parser.parse_args()
    if args.verify_cbgram:
        import pprint
        pprint.pprint(verify_cbgram_runtime())
        return
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
