from __future__ import annotations

import asyncio
import http.server
import importlib
import inspect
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

_TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{20,}$")
_API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_SECRET_PATTERNS = (
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)(bot_token|api_hash|cookie|authorization)\s*=\s*[^\s]+"),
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


def _normalize_credentials_from_env() -> tuple[str, str, str]:
    bot_token = re.sub(r"\s+", "", os.getenv("BOT_TOKEN") or "")
    api_id_raw = re.sub(r"\s+", "", os.getenv("API_ID") or "")
    api_hash = re.sub(r"\s+", "", os.getenv("API_HASH") or "")
    return bot_token, api_id_raw, api_hash


def _parse_int_set(raw: str | None) -> set[int]:
    if not raw:
        return set()
    return {int(p.strip()) for p in raw.split(",") if p.strip().isdigit()}


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def detect_memory_bytes() -> int | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) * 1024
    return None


@dataclass(slots=True)
class RenderEnvironment:
    is_render: bool
    service_name: str | None
    service_type: str | None
    cpu_count_env: int | None
    configured_region: str
    persistent_disk_present: bool

    @classmethod
    def from_env(cls, data_dir: Path, configured_region: str = "singapore") -> "RenderEnvironment":
        cpu_raw = os.getenv("RENDER_CPU_COUNT")
        is_render = _parse_bool(os.getenv("RENDER"), False) or any(
            os.getenv(k) for k in ("RENDER_SERVICE_ID", "RENDER_SERVICE_NAME", "RENDER_INSTANCE_ID")
        )
        return cls(
            is_render=is_render,
            service_name=os.getenv("RENDER_SERVICE_NAME") or None,
            service_type=os.getenv("RENDER_SERVICE_TYPE") or None,
            cpu_count_env=int(cpu_raw) if cpu_raw and cpu_raw.isdigit() else None,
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
    def create(cls, render_env: RenderEnvironment, max_dl: int, max_ul: int) -> "ResourceManager":
        cpu = render_env.cpu_count_env or (os.cpu_count() or 1)
        mem = detect_memory_bytes()
        if mem is None or mem < 1024 * 1024 * 1024:
            return cls(cpu, mem, 1, 1, "low-memory")
        if mem < 4 * 1024 * 1024 * 1024:
            return cls(cpu, mem, min(max_dl, 2), min(max_ul, 2), "medium-memory")
        return cls(cpu, mem, max(1, max_dl), max(1, max_ul), "high-memory")


@dataclass(slots=True)
class BotConfig:
    bot_token: str
    api_id: int
    api_hash: str
    admin_ids: set[int] = field(default_factory=set)
    allowed_user_ids: set[int] = field(default_factory=set)
    bot_name: str = "AlienXBot"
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
    keep_files: bool = False
    auto_cleanup: bool = True
    log_level: str = "INFO"
    region: str = "singapore"

    @classmethod
    def from_env(cls) -> "BotConfig":
        bot_token, api_id_raw, api_hash = _normalize_credentials_from_env()
        errors: list[str] = []
        if not _TOKEN_RE.match(bot_token):
            errors.append("BOT_TOKEN format is invalid")
        if not api_id_raw.isdigit() or int(api_id_raw) <= 0:
            errors.append("API_ID must be a positive integer")
        if not _API_HASH_RE.match(api_hash):
            errors.append("API_HASH must be a 32-hex string")
        if errors:
            raise ValueError("Configuration validation failed: " + "; ".join(errors))

        max_mb_raw = re.sub(r"\s+", "", os.getenv("MAX_FILE_SIZE_MB") or "1900")
        max_mb = int(max_mb_raw) if max_mb_raw.isdigit() and int(max_mb_raw) > 0 else 1900
        return cls(
            bot_token=bot_token,
            api_id=int(api_id_raw),
            api_hash=api_hash,
            admin_ids=_parse_int_set(os.getenv("ADMIN_IDS")),
            allowed_user_ids=_parse_int_set(os.getenv("ALLOWED_USER_IDS")),
            bot_name=(os.getenv("BOT_NAME") or "AlienXBot").strip(),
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
            keep_files=_parse_bool(os.getenv("KEEP_FILES"), False),
            auto_cleanup=_parse_bool(os.getenv("AUTO_CLEANUP"), True),
            log_level=(os.getenv("LOG_LEVEL") or "INFO").upper(),
        )


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        for pattern in _SECRET_PATTERNS:
            rendered = pattern.sub("[REDACTED]", rendered)
        return rendered


def setup_logging(log_dir: Path, level_name: str = "INFO") -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("alienx_bot")
    logger.setLevel(getattr(logging, level_name.upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False
    formatter = RedactingFormatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logger.addHandler(console)
    file_handler = RotatingFileHandler(log_dir / "bot.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    return logger


def format_welcome_message(username: str | None, first_name: str | None = None) -> str:
    clean = (username or "").lstrip("@").strip()
    target = f"@{clean}" if clean else (first_name or "there").strip() or "there"
    return (
        "⚡ UNIVERSAL MEDIA DOWNLOADER\n\n"
        f"Welcome, {target}!\n"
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
    if not host or host in _BLOCKED_HOSTS or parsed.username or parsed.password:
        return False, None, "URL host or credentials are not allowed."
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_private or addr.is_loopback or addr.is_link_local or any(addr in net for net in _PRIVATE_NETWORKS):
            return False, None, "Private or loopback IP URLs are blocked."
    except ValueError:
        pass
    return True, (host.replace(".", "_")[:32] or "media"), "ok"


def sanitize_filename(name: str, fallback: str = "media", max_len: int = 96) -> str:
    cleaned = _UNSAFE_FILENAME_CHARS.sub("_", name.replace("\\", "_").replace("/", "_")).strip("._")
    return (cleaned or fallback)[:max_len]


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        await self._conn.execute("PRAGMA journal_mode=WAL;")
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


@dataclass(slots=True)
class MediaProbe:
    container: str
    duration_sec: float
    width: int
    height: int
    size_bytes: int


async def probe_media(path: Path, timeout_sec: float = 30.0) -> MediaProbe:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe executable not found in PATH")
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {stderr.decode(errors='replace')[:300]}")
    payload = json.loads(stdout.decode("utf-8"))
    video = next((s for s in payload.get("streams", []) if s.get("codec_type") == "video"), {})
    fmt = payload.get("format", {})
    return MediaProbe(
        container=str(fmt.get("format_name", "unknown")),
        duration_sec=float(fmt.get("duration") or 0.0),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        size_bytes=path.stat().st_size,
    )


class MediaDownloader:
    def __init__(self, max_file_size_bytes: int, timeout_sec: int) -> None:
        self.max_file_size_bytes = max_file_size_bytes
        self.timeout_sec = timeout_sec

    async def download_media(self, url: str, slug: str, output_dir: Path) -> tuple[Path, MediaProbe]:
        safe_stem = sanitize_filename(f"{slug}_{uuid.uuid4().hex[:8]}", fallback=slug)
        out_template = str(output_dir / f"{safe_stem}.%(ext)s")

        def _download() -> Path:
            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "format": "bv*+ba/b",
                "merge_output_format": "mp4",
                "outtmpl": out_template,
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            files = sorted(output_dir.glob(f"{safe_stem}.*"), key=lambda p: p.stat().st_size, reverse=True)
            if not files:
                raise RuntimeError("Downloaded media file not found")
            return files[0]

        media_path = await asyncio.wait_for(asyncio.to_thread(_download), timeout=float(self.timeout_sec))
        if media_path.stat().st_size > self.max_file_size_bytes:
            raise ValueError("Downloaded file exceeds MAX_FILE_SIZE_MB")
        return media_path, await probe_media(media_path)


class TelegramTransferEngine:
    def __init__(self, client: Any) -> None:
        self.client = client

    async def upload_media(self, chat_id: int, media_path: Path, caption: str) -> None:
        _ = (chat_id, media_path, caption)
        raise NotImplementedError(
            "CBGram MTProto upload is gated until the installed cbgram wheel's send_video/send_document API is verified."
        )


def build_cbgram_client(config: BotConfig) -> Any:
    cbgram_mod = importlib.import_module("cbgram")
    importlib.import_module("cbcrypto")
    client_cls = getattr(cbgram_mod, "Client", None)
    if client_cls is None:
        raise RuntimeError("cbgram.Client not found")
    config.session_dir.mkdir(parents=True, exist_ok=True)
    return client_cls(
        name=str(config.session_dir / config.bot_name),
        api_id=config.api_id,
        api_hash=config.api_hash,
        bot_token=config.bot_token,
    )


def _start_optional_health_server(logger: logging.Logger) -> http.server.ThreadingHTTPServer | None:
    bind_flag = _parse_bool(os.getenv("RENDER_PORT_BIND"), False)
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
    threading.Thread(target=server.serve_forever, name="render-health-http", daemon=True).start()
    logger.info("Bound optional health server on 0.0.0.0:%d", port)
    return server


async def run() -> None:
    load_dotenv()
    config = BotConfig.from_env()
    logger = setup_logging(config.log_dir, config.log_level)
    render_env = RenderEnvironment.from_env(config.session_dir)
    resources = ResourceManager.create(render_env, config.max_concurrent_downloads, config.max_concurrent_uploads)

    for d in (config.download_dir, config.thumbnail_dir, config.temp_dir, config.session_dir, config.database_path.parent):
        d.mkdir(parents=True, exist_ok=True)

    db = Database(config.database_path)
    await db.connect()

    client = build_cbgram_client(config)
    public_methods = [m for m in dir(client) if not m.startswith("_") and callable(getattr(client, m, None))]
    logger.warning(
        "Update handlers are NOT bound yet because cbgram message/callback API is unverified on this wheel; "
        "AlienXBot will not reply to /start or Instagram links. Client methods: %s",
        ", ".join(public_methods[:40]),
    )

    for method_name in ("start", "connect"):
        fn = getattr(client, method_name, None)
        if callable(fn):
            sig = inspect.signature(fn)
            res = fn() if len(sig.parameters) == 0 else fn()
            if hasattr(res, "__await__"):
                await res
            logger.info("Started cbgram client via %s()", method_name)
            break

    health_server = _start_optional_health_server(logger)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        if health_server is not None:
            health_server.shutdown()
            health_server.server_close()
        for method_name in ("stop", "disconnect"):
            fn = getattr(client, method_name, None)
            if callable(fn):
                res = fn()
                if hasattr(res, "__await__"):
                    await res
                break
        await db.close()


if __name__ == "__main__":
    asyncio.run(run())
