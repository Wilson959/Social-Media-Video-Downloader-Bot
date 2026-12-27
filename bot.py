#!/usr/bin/env python3
"""
CBGram x CBCrypto — Instagram Reels Downloader Bot
=================================================
Single-file production bot:
  * CBGram MTProto bot client (Pyrogram-compatible API)
  * CBCrypto Rust crypto/transfer engine
  * yt-dlp Instagram extraction
  * FFmpeg/FFprobe metadata + safe thumbnail conversion
  * asyncio task/queue management, live progress, SQLite stats
  * Render.com auto-detection and resource-aware concurrency

The bot only downloads content that is publicly or legitimately accessible.
It does not bypass authentication, private-account permissions, DRM or access
controls. Optional Instagram cookies may be supplied by the operator for
accounts/content they are authorized to access.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import html
import importlib.metadata as importlib_metadata
import json
import logging
import logging.handlers
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from unittest.mock import patch

import aiofiles
import aiosqlite
import yt_dlp
from dotenv import load_dotenv
from yt_dlp.utils import DownloadCancelled, DownloadError

# ---------------------------------------------------------------------------
# Environment must be prepared BEFORE importing CBGram/CBCrypto.
# ---------------------------------------------------------------------------
load_dotenv(Path(__file__).with_name(".env"), override=False)
os.environ.setdefault("CBGRAM_RUST_CORE", "1")
os.environ.setdefault("CBCRYPTO_DEBUG", "0")

CBGRAM_IMPORT_ERROR: Optional[BaseException] = None
try:
    from cbgram import Client, filters
    from cbgram.enums import ParseMode
    from cbgram.errors import FloodWait, RPCError
    from cbgram.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
except Exception as _exc:  # missing cbcrypto wheel / broken native extension
    CBGRAM_IMPORT_ERROR = _exc
    Client = filters = ParseMode = FloodWait = RPCError = None  # type: ignore[assignment]
    BotCommand = InlineKeyboardButton = InlineKeyboardMarkup = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MIB = 1024 * 1024
GIB = 1024 * MIB
DISK_RESERVE_BYTES = 256 * MIB
MIN_USABLE_DISK_BYTES = 8 * MIB

BOT_TOKEN_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{30,60}$")
API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

INSTAGRAM_HOSTS = frozenset(
    {
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
        "instagr.am",
        "www.instagr.am",
    }
)
_REEL_PATH_RE = re.compile(r"^/(?:reel|reels|p|tv)/[A-Za-z0-9_-]{3,}$")
_SHARE_PATH_RE = re.compile(r"^/share/(?:(?:reel|reels|p|tv)/)?[A-Za-z0-9_-]{3,}$")

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

logger = logging.getLogger("reelsbot")

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class ConfigError(RuntimeError):
    pass


class UserError(Exception):
    """A user-facing failure with a safe message."""


class DownloadTimeout(UserError):
    pass


class UploadError(UserError):
    pass


class MediaError(UserError):
    pass


# ---------------------------------------------------------------------------
# Logging with secret redaction
# ---------------------------------------------------------------------------
class RedactingFormatter(logging.Formatter):
    def __init__(self, fmt: str, datefmt: Optional[str], secrets: Iterable[str]):
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._secrets = tuple(s for s in secrets if s and len(s) >= 8)

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, "***")
        text = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b", "***BOT_TOKEN***", text)
        return text


def setup_logging(cfg: "Config") -> None:
    fmt = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    level = getattr(logging, cfg.log_level, logging.INFO)

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)

    formatter = RedactingFormatter(fmt, datefmt, (cfg.bot_token, cfg.api_hash))

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    console.setLevel(level)

    file_handler = logging.handlers.RotatingFileHandler(
        cfg.log_dir / "bot.log",
        maxBytes=10 * MIB,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(level)

    root.addHandler(console)
    root.addHandler(file_handler)

    # Keep third-party logs useful but not chatty on small disks.
    logging.getLogger("cbgram").setLevel(logging.WARNING)
    logging.getLogger("yt_dlp").setLevel(logging.WARNING)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class Config:
    bot_token: str
    api_id: int
    api_hash: str
    bot_name: str
    admin_ids: frozenset[int]
    allowed_user_ids: frozenset[int]
    data_dir: Path
    download_dir: Path
    session_dir: Path
    database_path: Path
    log_dir: Path
    max_file_size_bytes: int
    max_concurrent_downloads: int
    max_concurrent_uploads: int
    download_timeout: int
    upload_timeout: int
    keep_files: bool
    auto_cleanup: bool
    log_level: str
    render_region: str
    cookies_file: Optional[Path]
    user_cooldown: int

    @property
    def session_name(self) -> str:
        name = re.sub(r"[^A-Za-z0-9_]", "_", self.bot_name)[:40]
        return name or "instagram_reels_bot"


def _parse_id_set(errors: list[str], name: str) -> frozenset[int]:
    raw = (os.environ.get(name, "") or "").strip()
    if not raw:
        return frozenset()
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
            if value <= 0:
                raise ValueError
            out.add(value)
        except ValueError:
            errors.append(f"{name} must contain only positive integer IDs")
    return frozenset(out)


def load_config() -> Config:
    errors: list[str] = []

    def env(name: str, default: str = "") -> str:
        return (os.environ.get(name, default) or "").strip()

    def int_env(name: str, default: int, lo: int, hi: int) -> int:
        raw = env(name)
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            errors.append(f"{name} must be an integer")
            return default
        if not lo <= value <= hi:
            errors.append(f"{name} must be between {lo} and {hi}")
            return default
        return value

    def bool_env(name: str, default: bool) -> bool:
        raw = env(name).lower()
        if not raw:
            return default
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off"}:
            return False
        errors.append(f"{name} must be true or false")
        return default

    def path_env(name: str, default: str) -> Path:
        raw = env(name) or default
        try:
            path = Path(raw).expanduser().resolve()
        except OSError:
            errors.append(f"{name} is not a valid path")
            return Path(default).resolve()
        if str(path) == path.anchor:
            errors.append(f"{name} must not be the filesystem root")
        return path

    token = env("BOT_TOKEN")
    if not token:
        errors.append("BOT_TOKEN is required")
    elif not BOT_TOKEN_RE.match(token):
        errors.append("BOT_TOKEN does not look like a Telegram bot token")

    api_id_raw = env("API_ID")
    api_id = 0
    if not api_id_raw:
        errors.append("API_ID is required")
    else:
        try:
            api_id = int(api_id_raw)
            if not 1 <= api_id <= 2_147_483_647:
                raise ValueError
        except ValueError:
            errors.append("API_ID must be a positive integer")

    api_hash = env("API_HASH")
    if not api_hash:
        errors.append("API_HASH is required")
    elif not API_HASH_RE.match(api_hash):
        errors.append("API_HASH must be 32 hexadecimal characters")

    admin_ids = _parse_id_set(errors, "ADMIN_IDS")
    allowed_user_ids = _parse_id_set(errors, "ALLOWED_USER_IDS")

    bot_name = env("BOT_NAME", "Instagram_Reels_Bot") or "Instagram_Reels_Bot"
    if not re.fullmatch(r"[A-Za-z0-9_]{1,40}", bot_name):
        errors.append("BOT_NAME may contain only letters, digits and underscores (max 40)")
        bot_name = "Instagram_Reels_Bot"

    data_dir = path_env("DATA_DIR", "/app/data")
    download_dir = path_env("DOWNLOAD_DIR", str(data_dir / "downloads"))
    session_dir = path_env("SESSION_DIR", str(data_dir / "sessions"))
    database_path = path_env("DATABASE_PATH", str(data_dir / "database" / "bot.db"))
    log_dir = path_env("LOG_DIR", str(data_dir / "logs"))

    for label, path in (
        ("DATA_DIR", data_dir),
        ("DOWNLOAD_DIR", download_dir),
        ("SESSION_DIR", session_dir),
        ("DATABASE_PATH parent", database_path.parent),
        ("LOG_DIR", log_dir),
    ):
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            errors.append(f"{label}: cannot create directory ({exc.strerror})")
            continue
        if not path.is_dir():
            errors.append(f"{label}: path is not a directory")
            continue
        try:
            probe = path / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError:
            errors.append(f"{label}: directory is not writable")

    max_file_mb = int_env("MAX_FILE_SIZE_MB", 1900, 1, 2000)
    max_concurrent_downloads = int_env("MAX_CONCURRENT_DOWNLOADS", 2, 1, 8)
    max_concurrent_uploads = int_env("MAX_CONCURRENT_UPLOADS", 2, 1, 8)
    download_timeout = int_env("DOWNLOAD_TIMEOUT", 600, 30, 3600)
    upload_timeout = int_env("UPLOAD_TIMEOUT", 1800, 60, 7200)
    user_cooldown = int_env("USER_COOLDOWN_SECONDS", 8, 0, 300)

    keep_files = bool_env("KEEP_FILES", False)
    auto_cleanup = bool_env("AUTO_CLEANUP", True)

    log_level = env("LOG_LEVEL", "INFO").upper() or "INFO"
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        errors.append("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        log_level = "INFO"

    region = env("RENDER_REGION").lower()
    if region and not re.fullmatch(r"[a-z0-9-]{1,32}", region):
        errors.append("RENDER_REGION must be lowercase letters, digits and hyphens")

    cookies_file: Optional[Path] = None
    cookies_raw = env("INSTAGRAM_COOKIES_FILE")
    if cookies_raw:
        try:
            candidate = Path(cookies_raw).expanduser().resolve()
            if not candidate.is_file() or not os.access(candidate, os.R_OK):
                errors.append("INSTAGRAM_COOKIES_FILE is set but the file is not readable")
            else:
                cookies_file = candidate
        except OSError:
            errors.append("INSTAGRAM_COOKIES_FILE is not a valid path")

    if errors:
        raise ConfigError("\n".join(f"- {item}" for item in errors))

    return Config(
        bot_token=token,
        api_id=api_id,
        api_hash=api_hash,
        bot_name=bot_name,
        admin_ids=admin_ids,
        allowed_user_ids=allowed_user_ids,
        data_dir=data_dir,
        download_dir=download_dir,
        session_dir=session_dir,
        database_path=database_path,
        log_dir=log_dir,
        max_file_size_bytes=max_file_mb * MIB,
        max_concurrent_downloads=max_concurrent_downloads,
        max_concurrent_uploads=max_concurrent_uploads,
        download_timeout=download_timeout,
        upload_timeout=upload_timeout,
        keep_files=keep_files,
        auto_cleanup=auto_cleanup,
        log_level=log_level,
        render_region=region,
        cookies_file=cookies_file,
        user_cooldown=user_cooldown,
    )


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def human_bytes(value: float) -> str:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    if number <= 0:
        return "0 B"
    if number < 1024:
        return f"{int(number)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        number /= 1024.0
        if number < 1024.0:
            return f"{number:.1f} {unit}"
    return f"{number:.1f} PB"


def human_speed(value: Optional[float]) -> str:
    if not value or value <= 0:
        return "—"
    return f"{human_bytes(value)}/s"


def human_eta(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    try:
        total = int(max(0, float(seconds)))
    except (TypeError, ValueError):
        return "—"
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def human_duration(seconds: float) -> str:
    total = int(max(0, seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def truncate(text: Any, limit: int) -> str:
    raw = str(text or "")
    if len(raw) <= limit:
        return raw
    return raw[: max(0, limit - 1)] + "…"


def escape(text: Any) -> str:
    return html.escape(str(text), quote=False)


def sanitize_filename(name: Any, max_len: int = 80) -> str:
    raw = str(name or "file")
    raw = re.sub(r"[^A-Za-z0-9._-]+", "_", raw, flags=re.ASCII)
    raw = raw.replace("..", "_")
    raw = raw.strip(" ._-")
    raw = re.sub(r"_+", "_", raw)
    if not raw:
        raw = "file"
    return raw[:max_len]


def progress_bar(percent: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, percent))
    filled = int(round(pct / 100.0 * width))
    return "█" * filled + "░" * (width - filled)


# ---------------------------------------------------------------------------
# Instagram URL validation / share-link resolution
# ---------------------------------------------------------------------------
def validate_instagram_url(raw_url: str) -> str:
    if not isinstance(raw_url, str):
        raise ValueError("URL must be text.")
    url = raw_url.strip()
    if not url:
        raise ValueError("URL is empty.")
    if len(url) > 2048:
        raise ValueError("URL is too long.")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("URL contains whitespace or control characters.")

    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise ValueError("URL is malformed.") from exc

    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError("Only http/https Instagram links are supported.")
    if parts.username or parts.password:
        raise ValueError("URL must not contain credentials.")
    if parts.port not in (None, 80, 443):
        raise ValueError("URL contains an invalid port.")

    host = (parts.hostname or "").lower()
    if host not in INSTAGRAM_HOSTS:
        raise ValueError("Only instagram.com links are supported.")
    if host in {"instagr.am", "www.instagr.am"}:
        host = "www.instagram.com"
    elif host in {"instagram.com", "m.instagram.com"}:
        host = "www.instagram.com"

    path = parts.path or "/"
    if not path.startswith("/"):
        raise ValueError("URL path is invalid.")
    if "%" in path or "\\" in path or "//" in path:
        raise ValueError("URL path contains unsafe characters.")
    unquoted = urllib.parse.unquote(path)
    if ".." in unquoted:
        raise ValueError("URL path contains traversal segments.")
    path = unquoted.rstrip("/")
    if not path:
        raise ValueError("URL path is empty.")

    if not (_REEL_PATH_RE.match(path) or _SHARE_PATH_RE.match(path)):
        raise ValueError(
            "Unsupported Instagram URL. Send a Reel, post, TV or share link."
        )

    return urllib.parse.urlunsplit(("https", host, path, "", ""))


def needs_share_resolution(normalized_url: str) -> bool:
    try:
        return urllib.parse.urlsplit(normalized_url).path.startswith("/share/")
    except ValueError:
        return False


class _InstagramRedirectGuard(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            parts = urllib.parse.urlsplit(newurl)
        except ValueError as exc:
            raise urllib.error.HTTPError(
                newurl, code, "Invalid redirect", headers, fp
            ) from exc
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or host not in INSTAGRAM_HOSTS:
            raise urllib.error.HTTPError(
                newurl, code, "Redirect blocked by host allowlist", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def resolve_instagram_share_url_sync(normalized_url: str) -> str:
    """Follow an Instagram /share/ redirect, enforcing an Instagram-only allowlist."""
    request = urllib.request.Request(
        normalized_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_InstagramRedirectGuard)
    with opener.open(request, timeout=20) as response:
        final_url = response.geturl()

    validated = validate_instagram_url(final_url)
    if urllib.parse.urlsplit(validated).path.startswith("/share/"):
        raise ValueError("Share link did not resolve to a direct Reel URL.")
    return validated


# ---------------------------------------------------------------------------
# Resource detection / Render integration
# ---------------------------------------------------------------------------
def render_detected() -> bool:
    value = (os.environ.get("RENDER") or "").strip().lower()
    return value not in {"", "0", "false", "no"} or bool(
        os.environ.get("RENDER_SERVICE_ID")
    )


def detect_cpu() -> tuple[float, str]:
    raw = (os.environ.get("RENDER_CPU_COUNT") or "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value, "RENDER_CPU_COUNT"
        except ValueError:
            pass
    count = os.cpu_count() or 1
    return float(count), "os.cpu_count"


def detect_memory_bytes() -> tuple[int, str]:
    for path, source in (
        ("/sys/fs/cgroup/memory.max", "cgroup v2 limit"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "cgroup v1 limit"),
    ):
        try:
            raw = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if raw in {"", "max"}:
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if 0 < value < (1 << 60):
            return value, source

    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        if total > 0:
            return int(total), "system memory"
    except (ValueError, OSError, AttributeError):
        pass

    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024, "system memory"
    except (OSError, ValueError, IndexError):
        pass

    return 0, "unknown"


def detect_os_name() -> str:
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.platform()


class ResourceManager:
    def __init__(self, cfg: "Config"):
        self.cfg = cfg
        self.cpu_count, self.cpu_source = detect_cpu()
        self.memory_bytes, self.memory_source = detect_memory_bytes()
        self.profile, self.download_limit, self.upload_limit = self._choose_profile()
        self.disk = shutil.disk_usage(cfg.data_dir)

    def _choose_profile(self) -> tuple[str, int, int]:
        memory_mb = self.memory_bytes / MIB if self.memory_bytes else 0.0

        if self.memory_bytes <= 0:
            # Unknown memory: be conservative based on CPU.
            profile = "low" if self.cpu_count < 2 else "medium"
        elif memory_mb <= 640 or self.cpu_count < 1:
            profile = "low"
        elif memory_mb <= 2048:
            profile = "medium"
        else:
            profile = "high"

        if profile == "low":
            dl, ul = 1, 1
        elif profile == "medium":
            dl, ul = min(self.cfg.max_concurrent_downloads, 2), min(
                self.cfg.max_concurrent_uploads, 2
            )
        else:
            dl, ul = self.cfg.max_concurrent_downloads, self.cfg.max_concurrent_uploads

        dl = max(1, min(dl, self.cfg.max_concurrent_downloads))
        ul = max(1, min(ul, self.cfg.max_concurrent_uploads))
        return profile, dl, ul

    def refresh_disk(self) -> shutil._ntuple_diskusage:
        self.disk = shutil.disk_usage(self.cfg.data_dir)
        return self.disk

    def effective_max_file_bytes(self) -> int:
        free = self.refresh_disk().free
        usable = max(0, free - DISK_RESERVE_BYTES)
        return int(min(self.cfg.max_file_size_bytes, usable))

    def has_disk(self, required: int) -> bool:
        return self.refresh_disk().free >= required


# ---------------------------------------------------------------------------
# Health checks / startup report
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class Check:
    ok: bool
    label: str
    value: str
    required: bool = True


def check_cbgram_import() -> tuple[bool, str]:
    if CBGRAM_IMPORT_ERROR is not None:
        return (
            False,
            f"import failed: {type(CBGRAM_IMPORT_ERROR).__name__}: {CBGRAM_IMPORT_ERROR}",
        )
    try:
        version = importlib_metadata.version("cbgram")
    except Exception:
        version = "unknown"
    return True, version


def check_cbcrypto() -> tuple[bool, str]:
    try:
        import cbcrypto  # noqa: WPS433

        version = importlib_metadata.version("cbcrypto")
        backend = "unknown"
        if hasattr(cbcrypto, "backend"):
            with contextlib.suppress(Exception):
                backend = str(cbcrypto.backend())
        return True, f"{version} ({backend})"
    except Exception as exc:
        return False, f"unavailable: {type(exc).__name__}: {exc}"


def check_ffmpeg() -> tuple[bool, str]:
    exe = shutil.which("ffmpeg")
    if not exe:
        return False, "not found"
    try:
        result = subprocess.run(
            [exe, "-version"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except Exception as exc:
        return False, f"error: {type(exc).__name__}: {exc}"
    if result.returncode != 0:
        return False, "nonzero exit status"
    first = (result.stdout or "").splitlines()[0] if result.stdout else ""
    match = re.search(r"ffmpeg version (\S+)", first)
    return True, match.group(1) if match else "present"


def check_ffprobe() -> tuple[bool, str]:
    exe = shutil.which("ffprobe")
    return (True, "present") if exe else (False, "not found")


def check_storage(cfg: "Config") -> tuple[bool, str]:
    try:
        probe = cfg.data_dir / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True, "writable"
    except OSError as exc:
        return False, f"not writable ({exc.strerror})"


def check_network() -> tuple[bool, str]:
    try:
        with socket.create_connection(("api.telegram.org", 443), timeout=8):
            return True, "reachable (api.telegram.org:443)"
    except OSError as exc:
        return False, f"unreachable ({exc})"


async def collect_checks(
    cfg: "Config",
    resources: ResourceManager,
    telegram_ok: bool,
    telegram_value: str,
) -> list[Check]:
    ffmpeg_ok, ffmpeg_value = await asyncio.to_thread(check_ffmpeg)
    ffprobe_ok, ffprobe_value = await asyncio.to_thread(check_ffprobe)
    cbgram_ok, cbgram_value = check_cbgram_import()
    crypto_ok, crypto_value = check_cbcrypto()
    storage_ok, storage_value = check_storage(cfg)
    network_ok, network_value = await asyncio.to_thread(check_network)

    disk = resources.refresh_disk()
    is_render = render_detected()

    checks: list[Check] = []
    checks.append(
        Check(
            True,
            "Hosting",
            "Render" if is_render else "Generic VPS / container (Render not detected)",
            required=False,
        )
    )
    if is_render:
        checks.append(
            Check(
                True,
                "Service",
                os.environ.get("RENDER_SERVICE_NAME")
                or os.environ.get("RENDER_SERVICE_ID")
                or "unknown",
                required=False,
            )
        )
        checks.append(
            Check(
                True,
                "Service Type",
                os.environ.get("RENDER_SERVICE_TYPE") or "unknown",
                required=False,
            )
        )
    else:
        checks.append(Check(True, "Service", "not on Render", required=False))
        checks.append(Check(True, "Service Type", "not on Render", required=False))

    # Render does not expose the actual region at runtime. Never claim a value
    # that could not be verified.
    region = cfg.render_region or (os.environ.get("RENDER_REGION") or "").strip().lower()
    if region:
        checks.append(
            Check(
                False,
                "Region",
                f"{region} (configured value; verify in Render dashboard)",
                required=False,
            )
        )
    else:
        checks.append(
            Check(
                False,
                "Region",
                "not exposed by Render (set RENDER_REGION only for reporting)",
                required=False,
            )
        )

    checks.append(
        Check(
            True,
            "CPU",
            f"{resources.cpu_count:g} vCPU ({resources.cpu_source})",
            required=False,
        )
    )
    checks.append(
        Check(
            True,
            "RAM",
            f"{human_bytes(resources.memory_bytes)} ({resources.memory_source})",
            required=False,
        )
    )
    checks.append(Check(True, "Python", platform.python_version(), required=False))
    checks.append(Check(True, "OS", detect_os_name(), required=False))
    checks.append(Check(True, "Arch", platform.machine(), required=False))
    checks.append(Check(cbgram_ok, "CBGram", cbgram_value, required=True))
    checks.append(Check(crypto_ok, "CBCrypto", crypto_value, required=True))
    checks.append(
        Check(
            True,
            "yt-dlp",
            getattr(yt_dlp.version, "__version__", "unknown"),
            required=False,
        )
    )
    checks.append(Check(ffmpeg_ok, "FFmpeg", ffmpeg_value, required=True))
    checks.append(Check(ffprobe_ok, "FFprobe", ffprobe_value, required=True))
    checks.append(
        Check(
            storage_ok and disk.free > MIN_USABLE_DISK_BYTES,
            "Storage",
            f"{human_bytes(disk.free)} free of {human_bytes(disk.total)} "
            f"({storage_value})",
            required=True,
        )
    )
    checks.append(Check(network_ok, "Network", network_value, required=True))
    checks.append(Check(telegram_ok, "Telegram", telegram_value, required=True))
    return checks


def checks_to_text(checks: list[Check], resources: ResourceManager) -> str:
    lines = ["CBGRAM × CBCRYPTO — HEALTH", ""]
    for check in checks:
        lines.append(f"[{'✓' if check.ok else '!'}] {check.label}: {check.value}")
    ready = all(check.ok for check in checks if check.required)
    lines.extend(
        [
            "",
            f"Performance Profile: {resources.profile}",
            f"Download Concurrency: {resources.download_limit}",
            f"Upload Concurrency: {resources.upload_limit}",
            "",
            f"Status: {'READY' if ready else 'NOT READY'}",
        ]
    )
    return "\n".join(lines)


def print_report(checks: list[Check], resources: ResourceManager) -> bool:
    lines = [
        "╔══════════════════════════════════╗",
        " CBGRAM × CBCRYPTO",
        " RENDER HOSTING ENGINE",
        "╚══════════════════════════════════╝",
        "",
    ]
    for check in checks:
        lines.append(f"[{'✓' if check.ok else '!'}] {check.label}: {check.value}")

    ready = all(check.ok for check in checks if check.required)
    lines.extend(
        [
            "",
            f"Performance Profile: {resources.profile}",
            f"Download Concurrency: {resources.download_limit}",
            f"Upload Concurrency: {resources.upload_limit}",
            "",
            f"Status: {'READY' if ready else 'NOT READY'}",
        ]
    )
    print("\n".join(lines), flush=True)
    return ready


# ---------------------------------------------------------------------------
# SQLite statistics / user preferences
# ---------------------------------------------------------------------------
class StatsDB:
    def __init__(self, path: Path):
        self.path = path
        self._conn: Optional[aiosqlite.Connection] = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.path))
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS counters (
                name TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                downloads INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_prefs (
                user_id INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (user_id, key)
            )
            """
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("StatsDB is not connected")
        return self._conn

    async def touch_user(self, user_id: int) -> None:
        now = time.time()
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO users (user_id, first_seen, last_seen, downloads)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(user_id) DO UPDATE SET last_seen = excluded.last_seen
                """,
                (user_id, now, now),
            )
            await self.conn.commit()

    async def bump(self, name: str, delta: int = 1) -> None:
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO counters (name, value) VALUES (?, ?)
                ON CONFLICT(name) DO UPDATE SET value = value + excluded.value
                """,
                (name, delta),
            )
            await self.conn.commit()

    async def record_success(self, user_id: int, uploaded_bytes: int) -> None:
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO counters (name, value) VALUES ('downloads_ok', 1)
                ON CONFLICT(name) DO UPDATE SET value = value + 1
                """
            )
            await self.conn.execute(
                """
                INSERT INTO counters (name, value) VALUES ('uploaded_bytes', ?)
                ON CONFLICT(name) DO UPDATE SET value = value + excluded.value
                """,
                (int(uploaded_bytes),),
            )
            await self.conn.execute(
                "UPDATE users SET downloads = downloads + 1, last_seen = ? WHERE user_id = ?",
                (time.time(), user_id),
            )
            await self.conn.commit()

    async def record_failure(self, user_id: int) -> None:
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO counters (name, value) VALUES ('downloads_failed', 1)
                ON CONFLICT(name) DO UPDATE SET value = value + 1
                """
            )
            await self.conn.execute(
                "UPDATE users SET last_seen = ? WHERE user_id = ?",
                (time.time(), user_id),
            )
            await self.conn.commit()

    async def get_counter(self, name: str) -> int:
        cursor = await self.conn.execute(
            "SELECT value FROM counters WHERE name = ?", (name,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else 0

    async def user_count(self) -> int:
        cursor = await self.conn.execute("SELECT COUNT(*) FROM users")
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else 0

    async def get_user_downloads(self, user_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT downloads FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else 0

    async def get_pref(self, user_id: int, key: str, default: str = "") -> str:
        cursor = await self.conn.execute(
            "SELECT value FROM user_prefs WHERE user_id = ? AND key = ?",
            (user_id, key),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return str(row[0]) if row else default

    async def set_pref(self, user_id: int, key: str, value: str) -> None:
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO user_prefs (user_id, key, value) VALUES (?, ?, ?)
                ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value
                """,
                (user_id, key, value),
            )
            await self.conn.commit()


# ---------------------------------------------------------------------------
# Live progress
# ---------------------------------------------------------------------------
class RateTracker:
    def __init__(self) -> None:
        self._last_time = 0.0
        self._last_value = 0
        self.rate = 0.0

    def update(self, value: int) -> float:
        now = time.monotonic()
        if not self._last_time:
            self._last_time = now
            self._last_value = value
            return self.rate
        if value < self._last_value:
            self._last_value = value
            self._last_time = now
            return self.rate
        elapsed = now - self._last_time
        if elapsed >= 0.4:
            instant = (value - self._last_value) / elapsed
            self.rate = instant if self.rate <= 0 else self.rate * 0.65 + instant * 0.35
            self._last_time = now
            self._last_value = value
        return self.rate


class LiveProgress:
    """Throttled message editor. push() may be called from another thread."""

    def __init__(
        self,
        message: Any,
        renderer: Callable[[dict[str, Any]], str],
        interval: float = 2.5,
    ):
        self._message = message
        self._renderer = renderer
        self._interval = interval
        self._payload: Optional[dict[str, Any]] = None
        self._event = asyncio.Event()
        self._stopped = False
        self._last_edit = 0.0
        self._task = asyncio.create_task(self._run())

    def push(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self._event.set()

    async def _run(self) -> None:
        try:
            while True:
                await self._event.wait()
                self._event.clear()
                if self._stopped:
                    return
                payload = self._payload
                if payload is None:
                    continue
                now = time.monotonic()
                wait = self._interval - (now - self._last_edit)
                if wait > 0:
                    await asyncio.sleep(wait)
                if self._stopped:
                    return
                text = self._renderer(payload)
                try:
                    await self._message.edit_text(text, parse_mode=ParseMode.HTML)
                    self._last_edit = time.monotonic()
                except FloodWait as exc:
                    seconds = int(getattr(exc, "value", 5) or 5)
                    await asyncio.sleep(min(max(seconds, 1), 60))
                except Exception:
                    # Message may have been deleted; keep the transfer running.
                    pass
        except asyncio.CancelledError:
            return

    async def stop(self, final_text: Optional[str] = None) -> None:
        if not self._stopped:
            self._stopped = True
            self._event.set()
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        if final_text is not None:
            with contextlib.suppress(Exception):
                await self._message.edit_text(final_text, parse_mode=ParseMode.HTML)


# ---------------------------------------------------------------------------
# yt-dlp downloader
# ---------------------------------------------------------------------------
class _YtDlpLogger:
    def __init__(self, target: logging.Logger):
        self._logger = target

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            self._logger.debug("yt-dlp: %s", msg)

    def info(self, msg: str) -> None:
        self._logger.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        self._logger.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        self._logger.error("yt-dlp: %s", msg)


def _pick_media_file(workdir: Path, entry: dict[str, Any]) -> Path:
    root = workdir.resolve()

    requested = entry.get("requested_downloads") or []
    for item in requested:
        candidate = item.get("filepath") if isinstance(item, dict) else None
        if not candidate:
            continue
        path = Path(candidate)
        with contextlib.suppress(OSError):
            if (
                path.is_file()
                and path.suffix.lower() in VIDEO_EXTS
                and path.resolve().is_relative_to(root)
            ):
                return path

    candidates: list[Path] = []
    for path in workdir.rglob("*"):
        if not path.is_file():
            continue
        if ".cache" in path.parts:
            continue
        if path.name.endswith(".part"):
            continue
        if path.suffix.lower() in IMAGE_EXTS:
            continue
        with contextlib.suppress(OSError):
            if path.resolve().is_relative_to(root):
                candidates.append(path)

    if not candidates:
        raise DownloadError("No downloadable media file was produced.")

    video_candidates = [p for p in candidates if p.suffix.lower() in VIDEO_EXTS]
    if video_candidates:
        return max(video_candidates, key=lambda p: p.stat().st_size)
    return max(candidates, key=lambda p: p.stat().st_size)


def _pick_thumbnail(workdir: Path, entry: dict[str, Any]) -> Optional[Path]:
    try:
        images = [
            path
            for path in workdir.iterdir()
            if path.is_file() and path.suffix.lower() in IMAGE_EXTS
        ]
    except OSError:
        return None
    if not images:
        return None
    media_id = str(entry.get("id") or "")
    for image in images:
        if image.stem == media_id:
            return image
    return images[0]


def _yt_dlp_download_sync(
    url: str,
    workdir: Path,
    base_opts: dict[str, Any],
    cancel_event: threading.Event,
    on_progress: Callable[[dict[str, Any]], None],
    max_bytes: int,
) -> dict[str, Any]:
    def hook(data: dict[str, Any]) -> None:
        if cancel_event.is_set():
            raise DownloadCancelled("cancelled by user")
        if data.get("status") == "downloading":
            info = data.get("info_dict") or {}
            title = info.get("title") or info.get("description") or ""
            payload = {
                "phase": "download",
                "downloaded": int(data.get("downloaded_bytes") or 0),
                "total": int(
                    data.get("total_bytes")
                    or data.get("total_bytes_estimate")
                    or 0
                ),
                "speed": data.get("speed"),
                "eta": data.get("eta"),
                "title": str(title)[:80],
            }
            with contextlib.suppress(RuntimeError):
                on_progress(payload)

    opts = dict(base_opts)
    opts["progress_hooks"] = [hook]

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            raise DownloadError("yt-dlp returned no media information.")

        entry = info
        if info.get("_type") in {"playlist", "multi_video"}:
            entries = info.get("entries") or []
            entry = None
            for item in entries:
                if item:
                    entry = item
                    break
            if entry is None:
                raise DownloadError("No downloadable video was found in this post.")

        path = _pick_media_file(workdir, entry)
        size = path.stat().st_size
        if size <= 0:
            raise DownloadError("Downloaded media file is empty.")
        if size > max_bytes:
            max_mb = max_bytes // MIB
            raise DownloadError(f"Video exceeds the configured size limit ({max_mb} MB).")

        thumb = _pick_thumbnail(workdir, entry)
        media_id = sanitize_filename(entry.get("id") or "reel", 40)
        extension = path.suffix.lower() or ".mp4"
        file_name = f"reel_{media_id}{extension}"

        return {
            "path": path,
            "thumb": thumb,
            "title": str(entry.get("title") or entry.get("description") or "Instagram Reel"),
            "uploader": str(
                entry.get("uploader")
                or entry.get("channel")
                or entry.get("creator")
                or "unknown"
            ),
            "duration": int(entry.get("duration") or 0),
            "width": int(entry.get("width") or 0),
            "height": int(entry.get("height") or 0),
            "filesize": size,
            "webpage_url": str(entry.get("webpage_url") or url),
            "media_id": media_id,
            "file_name": file_name,
        }


async def download_media(
    ctx: "BotContext",
    url: str,
    workdir: Path,
    cancel_event: threading.Event,
    progress: LiveProgress,
    max_bytes: int,
) -> dict[str, Any]:
    cfg = ctx.cfg
    base_opts: dict[str, Any] = {
        "format": "bestvideo+bestaudio/best",
        "outtmpl": str(workdir / "%(id)s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": False,
        "playlist_items": "1",
        "quiet": True,
        "no_warnings": False,
        "noprogress": True,
        "restrictfilenames": True,
        "windowsfilenames": True,
        "writethumbnail": True,
        "overwrites": True,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "file_access_retries": 3,
        "concurrent_fragment_downloads": 1,
        "socket_timeout": 30,
        "max_filesize": int(max_bytes),
        "cachedir": str(workdir / ".cache"),
        "http_headers": {"User-Agent": USER_AGENT},
        "logger": _YtDlpLogger(logger),
        "prefer_ffmpeg": True,
        "no_color": True,
    }
    if cfg.cookies_file is not None:
        base_opts["cookiefile"] = str(cfg.cookies_file)

    loop = asyncio.get_running_loop()

    def on_progress(payload: dict[str, Any]) -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(progress.push, payload)

    future = asyncio.to_thread(
        _yt_dlp_download_sync,
        url,
        workdir,
        base_opts,
        cancel_event,
        on_progress,
        max_bytes,
    )

    try:
        return await asyncio.wait_for(
            asyncio.shield(future), timeout=cfg.download_timeout
        )
    except asyncio.TimeoutError as exc:
        cancel_event.set()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(future), 15)
        raise DownloadTimeout(
            f"Download timed out after {cfg.download_timeout}s. "
            "The post may be large or Instagram is slow."
        ) from exc


# ---------------------------------------------------------------------------
# FFprobe / FFmpeg
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class ProbeInfo:
    duration: int
    width: int
    height: int
    video_codec: str
    audio_codec: str
    format_name: str
    bitrate: int
    is_video: bool
    has_audio: bool


async def ffprobe_json(path: Path) -> dict[str, Any]:
    args = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
    except asyncio.TimeoutError as exc:
        with contextlib.suppress(Exception):
            proc.kill()
            await proc.wait()
        raise MediaError("FFprobe timed out while inspecting the media.") from exc

    if proc.returncode != 0:
        detail = (stderr or b"").decode("utf-8", errors="replace")[:300]
        raise MediaError(f"FFprobe failed: {detail or 'unknown error'}")

    try:
        return json.loads((stdout or b"{}").decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise MediaError("FFprobe returned invalid metadata.") from exc


async def probe_media(path: Path) -> ProbeInfo:
    data = await ffprobe_json(path)
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    video_stream = None
    audio_stream = None
    for stream in streams:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and video_stream is None:
            disposition = stream.get("disposition") or {}
            if not disposition.get("attached_pic"):
                video_stream = stream
        elif codec_type == "audio" and audio_stream is None:
            audio_stream = stream

    width = int((video_stream or {}).get("width") or 0)
    height = int((video_stream or {}).get("height") or 0)

    rotation = 0
    for side_data in (video_stream or {}).get("side_data_list") or []:
        if isinstance(side_data, dict) and "rotation" in side_data:
            with contextlib.suppress(TypeError, ValueError):
                rotation = int(side_data["rotation"])
    if abs(rotation) == 90:
        width, height = height, width

    duration_float = 0.0
    with contextlib.suppress(TypeError, ValueError):
        duration_float = float(fmt.get("duration") or 0)
    if duration_float <= 0:
        with contextlib.suppress(TypeError, ValueError):
            duration_float = float((video_stream or {}).get("duration") or 0)

    bitrate = 0
    with contextlib.suppress(TypeError, ValueError):
        bitrate = int(fmt.get("bit_rate") or 0)

    extension = path.suffix.lower()
    is_video = bool(
        video_stream
        and extension in {".mp4", ".mov", ".m4v"}
        and duration_float > 0
    )

    return ProbeInfo(
        duration=max(0, int(round(duration_float))),
        width=max(0, width),
        height=max(0, height),
        video_codec=str((video_stream or {}).get("codec_name") or "none"),
        audio_codec=str((audio_stream or {}).get("codec_name") or "none"),
        format_name=str(fmt.get("format_name") or "unknown"),
        bitrate=max(0, bitrate),
        is_video=is_video,
        has_audio=audio_stream is not None,
    )


def container_label(probe: ProbeInfo) -> str:
    value = (probe.format_name or "").lower()
    if "mp4" in value or "mov" in value:
        return "MP4"
    if "matroska" in value or "webm" in value:
        return "MKV/WebM"
    return (probe.format_name.split(",")[0] or "unknown").upper()


def format_label(probe: ProbeInfo) -> str:
    return f"{container_label(probe)} · {probe.video_codec} / {probe.audio_codec}"


async def prepare_thumbnail(source: Optional[Path], workdir: Path) -> Optional[Path]:
    if source is None or not source.is_file():
        return None
    output = workdir / "thumb.jpg"
    vf = "scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease"

    for quality in ("5", "8", "10"):
        args = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-vf",
            vf,
            "-frames:v",
            "1",
            "-q:v",
            quality,
            str(output),
        ]
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.communicate(), timeout=60)
        if proc.returncode == 0 and output.is_file():
            size = output.stat().st_size
            if 0 < size < 200 * 1024:
                return output
        with contextlib.suppress(OSError):
            output.unlink()
    return None


# ---------------------------------------------------------------------------
# Task manager
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class ActiveTask:
    task: asyncio.Task
    cancel_event: threading.Event


class TaskManager:
    def __init__(self, download_limit: int, upload_limit: int):
        self.download_sem = asyncio.Semaphore(max(1, download_limit))
        self.upload_sem = asyncio.Semaphore(max(1, upload_limit))
        self._active: dict[int, ActiveTask] = {}

    def is_busy(self, user_id: int) -> bool:
        entry = self._active.get(user_id)
        return bool(entry and not entry.task.done())

    def start(
        self,
        user_id: int,
        coro_factory: Callable[[], Any],
        cancel_event: threading.Event,
    ) -> asyncio.Task:
        async def runner() -> None:
            try:
                await coro_factory()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled task error for user %s", user_id)

        task = asyncio.create_task(runner(), name=f"reel-{user_id}")
        self._active[user_id] = ActiveTask(task=task, cancel_event=cancel_event)
        task.add_done_callback(lambda finished: self._done(user_id, finished))
        return task

    def _done(self, user_id: int, task: asyncio.Task) -> None:
        entry = self._active.get(user_id)
        if entry and entry.task is task:
            self._active.pop(user_id, None)
        if task.cancelled():
            return
        with contextlib.suppress(Exception):
            if task.exception() is not None:
                logger.error("Task for user %s failed", user_id, exc_info=task.exception())

    def cancel(self, user_id: int) -> bool:
        entry = self._active.get(user_id)
        if not entry or entry.task.done():
            return False
        entry.cancel_event.set()
        entry.task.cancel()
        return True

    def active_count(self) -> int:
        return sum(1 for entry in self._active.values() if not entry.task.done())

    async def shutdown(self) -> None:
        entries = list(self._active.values())
        for entry in entries:
            entry.cancel_event.set()
            entry.task.cancel()
        if entries:
            await asyncio.gather(
                *(entry.task for entry in entries), return_exceptions=True
            )
        self._active.clear()


# ---------------------------------------------------------------------------
# Bot context
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class BotContext:
    cfg: Config
    resources: ResourceManager
    db: StatsDB
    tasks: TaskManager
    start_time: float
    last_submit: dict[int, float] = dataclasses.field(default_factory=dict)

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.cfg.admin_ids

    def is_allowed(self, user_id: int) -> bool:
        if self.is_admin(user_id):
            return True
        if not self.cfg.allowed_user_ids:
            return True
        return user_id in self.cfg.allowed_user_ids

    @property
    def uptime(self) -> float:
        return max(0.0, time.time() - self.start_time)


# ---------------------------------------------------------------------------
# UI text and keyboards
# ---------------------------------------------------------------------------
START_TEXT = (
    "⚡ <b>INSTAGRAM REELS DOWNLOADER</b>\n\n"
    "Welcome to the high-quality Instagram downloader.\n\n"
    "Send an Instagram Reel URL to begin.\n\n"
    "<code>https://www.instagram.com/reel/…</code>\n"
    "<code>https://www.instagram.com/share/…</code>"
)

DOWNLOAD_PROMPT = (
    "📥 <b>Send an Instagram Reel link</b>\n\n"
    "Paste a public Instagram URL:\n"
    "• <code>https://www.instagram.com/reel/…</code>\n"
    "• <code>https://www.instagram.com/share/…</code>\n\n"
    "The bot downloads the best available original video streams and uploads "
    "the result here."
)

HELP_TEXT = (
    "❓ <b>HELP</b>\n\n"
    "<b>How to use</b>\n"
    "1. Send or paste an Instagram Reel link.\n"
    "2. Wait for the download and upload progress.\n"
    "3. The video is delivered automatically.\n\n"
    "<b>Supported links</b>\n"
    "• <code>/reel/…</code> and <code>/reels/…</code>\n"
    "• <code>/p/…</code> and <code>/tv/…</code>\n"
    "• <code>/share/…</code> (redirects are resolved safely)\n\n"
    "<b>Limits</b>\n"
    "• Public or otherwise legitimately accessible content only.\n"
    "• Private accounts, DRM and login walls are not bypassed.\n"
    "• Large files may be rejected by Telegram or the configured size limit.\n\n"
    "<b>Commands</b>\n"
    "<code>/start</code> — main menu\n"
    "<code>/help</code> — this message\n"
    "<code>/settings</code> — delivery options\n"
    "<code>/stats</code> — statistics\n"
    "<code>/cancel</code> — cancel your active job\n"
    "<code>/id</code> — show your Telegram ID\n\n"
    "<b>Privacy</b>\n"
    "Temporary media is deleted after successful delivery unless the operator "
    "enabled KEEP_FILES. Logs never contain the bot token or API hash."
)

DENIED_TEXT = (
    "⛔ You are not authorized to use this bot. "
    "Ask the operator to add your Telegram ID to ALLOWED_USER_IDS."
)


def main_menu() -> Any:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📥 Download Reel", callback_data="menu:download"),
                InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings"),
            ],
            [
                InlineKeyboardButton("📊 Statistics", callback_data="menu:stats"),
                InlineKeyboardButton("❓ Help", callback_data="menu:help"),
            ],
        ]
    )


def back_menu() -> Any:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Back", callback_data="menu:home")]]
    )


def after_download_menu() -> Any:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📥 Download Another", callback_data="menu:download")],
            [InlineKeyboardButton("🏠 Main Menu", callback_data="menu:home")],
        ]
    )


def settings_menu(send_as_document: bool) -> Any:
    label = "📄 Send as document: ON" if send_as_document else "🎬 Send as video: ON"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(label, callback_data="pref:doc")],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu:home")],
        ]
    )


# ---------------------------------------------------------------------------
# Status renderers
# ---------------------------------------------------------------------------
def render_download_progress(payload: dict[str, Any], tracker: RateTracker) -> str:
    downloaded = int(payload.get("downloaded") or 0)
    total = int(payload.get("total") or 0)
    speed = payload.get("speed")
    tracked = tracker.update(downloaded)
    speed_value = float(speed) if speed else tracked
    eta = payload.get("eta")
    percent = (downloaded / total * 100.0) if total > 0 else 0.0
    title = escape(truncate(payload.get("title") or "Instagram Reel", 80))

    total_part = f" / {human_bytes(total)}" if total > 0 else ""
    return (
        "📥 <b>Downloading Instagram Reel</b>\n\n"
        f"<b>Title:</b> {title}\n"
        "<b>Quality:</b> best available original\n"
        "<b>Resolution:</b> source\n"
        "<b>Format:</b> MP4 (stream copy)\n\n"
        f"<b>Progress:</b> {percent:.1f}% {progress_bar(percent)}\n"
        f"<b>Downloaded:</b> {human_bytes(downloaded)}{total_part}\n"
        f"<b>Speed:</b> {human_speed(speed_value)}\n"
        f"<b>ETA:</b> {human_eta(eta)}"
    )


def render_upload_progress(payload: dict[str, Any], tracker: RateTracker) -> str:
    current = int(payload.get("current") or 0)
    total = int(payload.get("total") or 0)
    rate = tracker.update(current)
    percent = (current / total * 100.0) if total > 0 else 0.0
    eta = ((total - current) / rate) if rate > 0 and total > current else None

    total_part = f" / {human_bytes(total)}" if total > 0 else ""
    return (
        "⚡ <b>Uploading through CBGram</b>\n\n"
        f"<b>Progress:</b> {percent:.1f}% {progress_bar(percent)}\n"
        f"<b>Uploaded:</b> {human_bytes(current)}{total_part}\n"
        f"<b>Speed:</b> {human_speed(rate)}\n"
        f"<b>ETA:</b> {human_eta(eta)}"
    )


def build_caption(result: dict[str, Any], probe: ProbeInfo) -> str:
    title = escape(truncate(result.get("title") or "Instagram Reel", 80))
    uploader = escape(truncate(result.get("uploader") or "unknown", 40))
    url = escape(truncate(result.get("webpage_url") or "", 180))
    width = probe.width or result.get("width") or 0
    height = probe.height or result.get("height") or 0
    duration = probe.duration or result.get("duration") or 0
    return (
        f"🎬 <b>{title}</b>\n"
        f"👤 {uploader}\n"
        f"📐 {width}×{height} · {duration}s\n"
        f"💾 {human_bytes(result.get('filesize') or 0)}\n"
        f"🔗 {url}"
    )


def build_completion(result: dict[str, Any], probe: ProbeInfo, size: int) -> str:
    filename = escape(result.get("file_name") or result["path"].name)
    width = probe.width or result.get("width") or 0
    height = probe.height or result.get("height") or 0
    duration = probe.duration or result.get("duration") or 0
    return (
        "✅ <b>DOWNLOAD COMPLETED</b>\n\n"
        f"<b>File:</b> {filename}\n"
        f"<b>Resolution:</b> {width}×{height}\n"
        f"<b>Size:</b> {human_bytes(size)}\n"
        f"<b>Duration:</b> {duration}s\n"
        f"<b>Format:</b> {escape(format_label(probe))}"
    )


# ---------------------------------------------------------------------------
# Friendly error mapping
# ---------------------------------------------------------------------------
def friendly_media_error(exc: BaseException, cfg: Config) -> str:
    if isinstance(exc, (DownloadTimeout, UploadError, MediaError, UserError)):
        return str(exc)

    text = str(exc).lower()
    if "exceeds" in text:
        return "The video is larger than the configured size limit."

    if isinstance(exc, DownloadError) or "unsupported url" in text:
        if "login" in text or "cookie" in text or "sign in" in text:
            message = (
                "Instagram requires a login for this content. The bot does not "
                "bypass authentication or private-account restrictions."
            )
            if cfg.cookies_file is not None:
                message += " The configured Instagram cookies may have expired."
            return message
        if "rate" in text or "429" in text or "too many" in text:
            return (
                "Instagram rate-limited this request. Please wait a few minutes "
                "and try again."
            )
        if "private" in text:
            return "This post belongs to a private account and is not accessible."
        if "unsupported" in text:
            return "This Instagram URL is not supported. Send a Reel, post or share link."
        if "no video" in text or "no formats" in text:
            return "No downloadable video was found in this post."
        if "not available" in text or "unavailable" in text or "removed" in text:
            return "This post is unavailable or has been removed."
        if "timed out" in text or "timeout" in text:
            return "Instagram did not respond in time. Please try again."
        if "ffprobe" in text or "ffmpeg" in text:
            return "The downloaded file could not be processed by FFmpeg/FFprobe."
        return "Instagram download failed. The post may be unavailable or restricted."

    if "ffprobe" in text or "ffmpeg" in text:
        return "The downloaded file could not be processed by FFmpeg/FFprobe."

    return "Download failed due to an unexpected error. Technical details were logged."


def friendly_upload_error(exc: BaseException) -> str:
    text = str(exc).lower()
    if "timeout" in text or "timed out" in text:
        return "Upload timed out. Telegram or the network is slow; try again later."
    if "media" in text or "file" in text or "content" in text:
        return (
            "Telegram rejected the media file. Enable “Send as document” in "
            "Settings and try again."
        )
    if "chat" in text or "forbidden" in text:
        return "The bot cannot send media to this chat."
    return "Telegram upload failed. The technical details were logged."


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------
async def _flood_send(factory: Callable[[], Any], attempts: int = 3) -> Any:
    last_error: Optional[BaseException] = None
    for _ in range(attempts):
        try:
            return await factory()
        except FloodWait as exc:
            wait = int(getattr(exc, "value", None) or getattr(exc, "x", 15) or 15)
            wait = min(max(wait, 1), 300)
            logger.warning("Telegram flood wait: sleeping %ss", wait)
            await asyncio.sleep(wait + 1)
            last_error = exc
        except RPCError as exc:
            match = re.search(r"FLOOD_WAIT_(\d+)", str(exc).upper())
            if match:
                wait = min(max(int(match.group(1)), 1), 300)
                await asyncio.sleep(wait + 1)
                last_error = exc
                continue
            raise
    if last_error is not None:
        raise last_error
    raise UploadError("Telegram send retries were exhausted.")


async def upload_with_fallback(
    ctx: "BotContext",
    client: Any,
    chat_id: int,
    result: dict[str, Any],
    probe: ProbeInfo,
    thumb: Optional[Path],
    progress: LiveProgress,
    user_id: int,
) -> Any:
    caption = build_caption(result, probe)
    file_name = result["file_name"]
    thumb_arg = str(thumb) if thumb else None

    loop = asyncio.get_running_loop()

    def on_progress(current: Any, total: Any, *args: Any) -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(
                progress.push,
                {
                    "phase": "upload",
                    "current": int(current or 0),
                    "total": int(total or 0),
                },
            )

    send_as_document = (
        await ctx.db.get_pref(user_id, "send_as_document", "0")
    ) == "1"

    if not send_as_document and probe.is_video:
        try:
            sent = await _flood_send(
                lambda: client.send_video(
                    chat_id,
                    str(result["path"]),
                    caption=caption,
                    duration=probe.duration,
                    width=probe.width,
                    height=probe.height,
                    thumb=thumb_arg,
                    file_name=file_name,
                    supports_streaming=True,
                    parse_mode=ParseMode.HTML,
                    progress=on_progress,
                )
            )
            if sent and (getattr(sent, "video", None) or getattr(sent, "document", None)):
                return sent
            logger.warning("send_video returned no media object; trying document")
        except FloodWait:
            raise
        except Exception as exc:
            logger.warning("send_video failed; falling back to document: %s", exc)

    sent = await _flood_send(
        lambda: client.send_document(
            chat_id,
            str(result["path"]),
            caption=caption,
            file_name=file_name,
            thumb=thumb_arg,
            parse_mode=ParseMode.HTML,
            progress=on_progress,
        )
    )
    if not sent or not getattr(sent, "document", None):
        raise UploadError("Telegram did not confirm the uploaded document.")
    return sent


# ---------------------------------------------------------------------------
# Cleanup / heartbeat
# ---------------------------------------------------------------------------
def purge_stale(download_dir: Path, max_age_seconds: float) -> int:
    removed = 0
    if not download_dir.is_dir():
        return 0
    cutoff = time.time() - max_age_seconds
    for child in download_dir.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if not child.name.startswith("job_"):
            continue
        try:
            if child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


async def remove_dir_safe(path: Path, download_dir: Path) -> None:
    if not path.exists() or path.is_symlink() or not path.is_dir():
        return
    try:
        path.resolve().relative_to(download_dir.resolve())
    except ValueError:
        return
    await asyncio.to_thread(shutil.rmtree, path, True)


async def heartbeat_loop(cfg: Config) -> None:
    path = cfg.log_dir / "heartbeat"
    while True:
        try:
            async with aiofiles.open(path, "w", encoding="utf-8") as handle:
                await handle.write(str(time.time()))
        except Exception:
            logger.exception("Heartbeat write failed")
        await asyncio.sleep(30)


async def cleanup_loop(ctx: "BotContext") -> None:
    while True:
        await asyncio.sleep(1800)
        if not ctx.cfg.auto_cleanup:
            continue
        try:
            removed = await asyncio.to_thread(
                purge_stale, ctx.cfg.download_dir, 6 * 3600
            )
            if removed:
                logger.info("Cleanup removed %s stale job directories", removed)
        except Exception:
            logger.exception("Periodic cleanup failed")


# ---------------------------------------------------------------------------
# Reel processing pipeline
# ---------------------------------------------------------------------------
async def _safe_edit(message: Any, text: str, markup: Any = None) -> None:
    with contextlib.suppress(Exception):
        await message.edit_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
        )


async def _fail_status(status: Any, text: str) -> None:
    await _safe_edit(
        status,
        f"❌ <b>Download failed</b>\n\n{escape(text)}",
        back_menu(),
    )


async def process_reel(
    ctx: "BotContext",
    client: Any,
    message: Any,
    url: str,
    cancel_event: threading.Event,
) -> None:
    cfg = ctx.cfg
    user_id = message.from_user.id
    workdir = cfg.download_dir / f"job_{uuid.uuid4().hex}"
    status = await message.reply_text(
        "⏳ <b>Preparing…</b>", parse_mode=ParseMode.HTML
    )

    ok = False
    timed_out = False
    dl_progress: Optional[LiveProgress] = None
    ul_progress: Optional[LiveProgress] = None

    try:
        await ctx.db.touch_user(user_id)
        workdir.mkdir(parents=True, exist_ok=False)

        effective_max = ctx.resources.effective_max_file_bytes()
        if effective_max < MIN_USABLE_DISK_BYTES:
            raise UserError(
                "The server does not have enough free disk space to download media. "
                "Try again later or increase the disk."
            )

        if needs_share_resolution(url):
            await _safe_edit(status, "🔗 <b>Resolving share link…</b>")
            try:
                url = await asyncio.wait_for(
                    asyncio.to_thread(resolve_instagram_share_url_sync, url),
                    timeout=30,
                )
            except Exception as exc:
                raise UserError(
                    "Could not resolve this share link. Open Instagram and copy "
                    "the direct Reel link instead."
                ) from exc

        dl_tracker = RateTracker()
        dl_progress = LiveProgress(
            status, lambda payload: render_download_progress(payload, dl_tracker)
        )

        cancel_event.clear()
        async with ctx.tasks.download_sem:
            result = await download_media(
                ctx, url, workdir, cancel_event, dl_progress, effective_max
            )

        await dl_progress.stop("🔎 <b>Inspecting media with FFprobe…</b>")

        probe = await probe_media(result["path"])
        size = result["path"].stat().st_size
        result["filesize"] = size

        if size > cfg.max_file_size_bytes:
            raise UserError(
                f"The video is larger than the configured limit "
                f"({cfg.max_file_size_bytes // MIB} MB)."
            )

        thumb = await prepare_thumbnail(result.get("thumb"), workdir)

        ul_tracker = RateTracker()
        ul_progress = LiveProgress(
            status, lambda payload: render_upload_progress(payload, ul_tracker)
        )

        try:
            async with ctx.tasks.upload_sem:
                sent = await asyncio.wait_for(
                    upload_with_fallback(
                        ctx, client, message.chat.id, result, probe, thumb,
                        ul_progress, user_id,
                    ),
                    timeout=cfg.upload_timeout,
                )
        finally:
            await ul_progress.stop()

        if not sent:
            raise UploadError("Telegram did not confirm the upload.")

        await ctx.db.record_success(user_id, size)
        ok = True

        completion = build_completion(result, probe, size)
        await _safe_edit(status, completion, after_download_menu())

    except asyncio.CancelledError:
        cancel_event.set()
        timed_out = True
        await _safe_edit(status, "🛑 <b>Cancelled.</b>", back_menu())
        raise
    except asyncio.TimeoutError:
        timed_out = True
        await _fail_status(
            status,
            f"Upload timed out after {cfg.upload_timeout}s. "
            "Telegram or the network is slow.",
        )
    except UserError as exc:
        timed_out = isinstance(exc, DownloadTimeout)
        await _fail_status(status, str(exc))
    except Exception as exc:
        timed_out = isinstance(exc, DownloadTimeout)
        logger.exception("Reel processing failed for user %s", user_id)
        await _fail_status(status, friendly_media_error(exc, cfg))
    finally:
        if dl_progress is not None:
            await dl_progress.stop()
        if ul_progress is not None:
            await ul_progress.stop()

        if not ok:
            with contextlib.suppress(Exception):
                await ctx.db.record_failure(user_id)

        if not timed_out and not cfg.keep_files:
            await remove_dir_safe(workdir, cfg.download_dir)


# ---------------------------------------------------------------------------
# Statistics / settings text
# ---------------------------------------------------------------------------
async def settings_text(ctx: "BotContext", user_id: int) -> str:
    send_as_document = (
        await ctx.db.get_pref(user_id, "send_as_document", "0")
    ) == "1"
    resources = ctx.resources
    return (
        "⚙️ <b>SETTINGS</b>\n\n"
        f"<b>Send as document:</b> {'ON' if send_as_document else 'OFF'}\n"
        f"<b>Auto-cleanup:</b> {'ON' if ctx.cfg.auto_cleanup else 'OFF'} (server)\n"
        f"<b>Keep files:</b> {'ON' if ctx.cfg.keep_files else 'OFF'} (server)\n"
        f"<b>Max file size:</b> {ctx.cfg.max_file_size_bytes // MIB} MB\n"
        f"<b>Download concurrency:</b> {resources.download_limit}\n"
        f"<b>Upload concurrency:</b> {resources.upload_limit}\n"
        f"<b>Per-user cooldown:</b> {ctx.cfg.user_cooldown}s"
    )


async def stats_text(ctx: "BotContext", user_id: int) -> str:
    successful = await ctx.db.get_counter("downloads_ok")
    failed = await ctx.db.get_counter("downloads_failed")
    uploaded = await ctx.db.get_counter("uploaded_bytes")
    users = await ctx.db.user_count()
    mine = await ctx.db.get_user_downloads(user_id)

    lines = [
        "📊 <b>STATISTICS</b>",
        "",
        "<b>Global</b>",
        f"• Successful downloads: {successful}",
        f"• Failed downloads: {failed}",
        f"• Data delivered: {human_bytes(uploaded)}",
        f"• Known users: {users}",
        "",
        "<b>Your activity</b>",
        f"• Downloads: {mine}",
    ]

    if ctx.is_admin(user_id):
        disk = ctx.resources.refresh_disk()
        lines.extend(
            [
                "",
                "<b>Admin</b>",
                f"• Uptime: {human_duration(ctx.uptime)}",
                f"• Active jobs: {ctx.tasks.active_count()}",
                f"• Disk free: {human_bytes(disk.free)} / {human_bytes(disk.total)}",
                f"• Profile: {ctx.resources.profile}",
            ]
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------
def register_handlers(app: Any, ctx: BotContext) -> None:
    async def _is_instagram_message(_flt: Any, _client: Any, message: Any) -> bool:
        text = (message.text or "").lower()
        return "instagram.com" in text

    instagram_filter = filters.create(_is_instagram_message)

    @app.on_message(filters.command("start") & filters.private)
    async def start_handler(client: Any, message: Any) -> None:
        user_id = message.from_user.id
        if not ctx.is_allowed(user_id):
            await message.reply_text(DENIED_TEXT)
            return
        await ctx.db.touch_user(user_id)
        await message.reply_text(
            START_TEXT,
            reply_markup=main_menu(),
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("help") & filters.private)
    async def help_handler(client: Any, message: Any) -> None:
        if not ctx.is_allowed(message.from_user.id):
            await message.reply_text(DENIED_TEXT)
            return
        await message.reply_text(
            HELP_TEXT,
            reply_markup=back_menu(),
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("settings") & filters.private)
    async def settings_handler(client: Any, message: Any) -> None:
        user_id = message.from_user.id
        if not ctx.is_allowed(user_id):
            await message.reply_text(DENIED_TEXT)
            return
        text = await settings_text(ctx, user_id)
        send_as_document = (
            await ctx.db.get_pref(user_id, "send_as_document", "0")
        ) == "1"
        await message.reply_text(
            text,
            reply_markup=settings_menu(send_as_document),
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("stats") & filters.private)
    async def stats_handler(client: Any, message: Any) -> None:
        user_id = message.from_user.id
        if not ctx.is_allowed(user_id):
            await message.reply_text(DENIED_TEXT)
            return
        await message.reply_text(
            await stats_text(ctx, user_id),
            reply_markup=back_menu(),
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("cancel") & filters.private)
    async def cancel_handler(client: Any, message: Any) -> None:
        user_id = message.from_user.id
        if not ctx.is_allowed(user_id):
            await message.reply_text(DENIED_TEXT)
            return
        if ctx.tasks.cancel(user_id):
            await message.reply_text("🛑 Cancellation requested.")
        else:
            await message.reply_text("You have no active download.")

    @app.on_message(filters.command("id") & filters.private)
    async def id_handler(client: Any, message: Any) -> None:
        await message.reply_text(
            f"👤 Your ID: <code>{message.from_user.id}</code>\n"
            f"💬 Chat ID: <code>{message.chat.id}</code>",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("health") & filters.private)
    async def health_handler(client: Any, message: Any) -> None:
        user_id = message.from_user.id
        if not ctx.is_admin(user_id):
            await message.reply_text(DENIED_TEXT)
            return
        checks = await collect_checks(
            ctx.cfg, ctx.resources, True, "connected (handler)"
        )
        text = checks_to_text(checks, ctx.resources)
        await message.reply_text(
            f"<pre>{escape(text)}</pre>",
            reply_markup=back_menu(),
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(instagram_filter & filters.private)
    async def url_handler(client: Any, message: Any) -> None:
        user_id = message.from_user.id
        if not ctx.is_allowed(user_id):
            await message.reply_text(DENIED_TEXT)
            return

        if ctx.tasks.is_busy(user_id):
            await message.reply_text(
                "⏳ You already have a download in progress. "
                "Send /cancel to stop it first."
            )
            return

        now = time.monotonic()
        previous = ctx.last_submit.get(user_id, 0.0)
        if ctx.cfg.user_cooldown and now - previous < ctx.cfg.user_cooldown:
            remaining = int(ctx.cfg.user_cooldown - (now - previous)) + 1
            await message.reply_text(
                f"🐢 Please wait about {remaining}s before sending another link."
            )
            return

        raw_text = (message.text or "").strip()
        try:
            url = validate_instagram_url(raw_text)
        except ValueError as exc:
            await message.reply_text(
                f"❌ {escape(str(exc))}\n\nSend a valid Instagram Reel URL."
            )
            return

        ctx.last_submit[user_id] = now
        cancel_event = threading.Event()
        ctx.tasks.start(
            user_id,
            lambda: process_reel(ctx, client, message, url, cancel_event),
            cancel_event,
        )

    @app.on_callback_query()
    async def callback_handler(client: Any, callback: Any) -> None:
        data = callback.data or ""
        user_id = callback.from_user.id

        if not ctx.is_allowed(user_id):
            with contextlib.suppress(Exception):
                await callback.answer(
                    "You are not authorized to use this bot.", show_alert=True
                )
            return

        with contextlib.suppress(Exception):
            await callback.answer()

        message = callback.message
        if message is None:
            return

        try:
            if data == "menu:home":
                await _safe_edit(message, START_TEXT, main_menu())
            elif data == "menu:download":
                await _safe_edit(message, DOWNLOAD_PROMPT, back_menu())
            elif data == "menu:settings":
                send_as_document = (
                    await ctx.db.get_pref(user_id, "send_as_document", "0")
                ) == "1"
                await _safe_edit(
                    message,
                    await settings_text(ctx, user_id),
                    settings_menu(send_as_document),
                )
            elif data == "menu:stats":
                await _safe_edit(
                    message, await stats_text(ctx, user_id), back_menu()
                )
            elif data == "menu:help":
                await _safe_edit(message, HELP_TEXT, back_menu())
            elif data == "pref:doc":
                current = await ctx.db.get_pref(user_id, "send_as_document", "0")
                new_value = "0" if current == "1" else "1"
                await ctx.db.set_pref(user_id, "send_as_document", new_value)
                await _safe_edit(
                    message,
                    await settings_text(ctx, user_id),
                    settings_menu(new_value == "1"),
                )
            elif data == "noop":
                return
            else:
                with contextlib.suppress(Exception):
                    await callback.answer("Unknown action.", show_alert=True)
        except Exception:
            logger.exception("Callback handler failed for data=%s", data)


# ---------------------------------------------------------------------------
# Client creation
# ---------------------------------------------------------------------------
def build_client(cfg: Config, resources: ResourceManager) -> Any:
    return Client(
        cfg.session_name,
        api_id=cfg.api_id,
        api_hash=cfg.api_hash,
        bot_token=cfg.bot_token,
        workdir=str(cfg.session_dir),
        workers=2 if resources.profile == "low" else 4,
        sleep_threshold=30,
    )


def secure_session_files(session_dir: Path) -> None:
    for path in session_dir.glob("*.session*"):
        with contextlib.suppress(OSError):
            path.chmod(0o600)


# ---------------------------------------------------------------------------
# Selftest
# ---------------------------------------------------------------------------
def run_selftest() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        results.append((name, bool(condition), detail))

    def expect_value_error(name: str, func: Callable[[], Any]) -> None:
        try:
            func()
        except ValueError:
            check(name, True)
        except Exception as exc:
            check(name, False, f"unexpected {type(exc).__name__}: {exc}")
        else:
            check(name, False, "did not raise ValueError")

    try:
        check(
            "validate direct reel URL",
            validate_instagram_url("https://www.instagram.com/reel/ABC123xyz/")
            == "https://www.instagram.com/reel/ABC123xyz",
        )
        check(
            "normalize http + query + instagram.com",
            validate_instagram_url(
                "http://instagram.com/reel/ABC123xyz?igsh=abc"
            )
            == "https://www.instagram.com/reel/ABC123xyz",
        )
        check(
            "validate share URL",
            validate_instagram_url("https://www.instagram.com/share/BAabc123")
            == "https://www.instagram.com/share/BAabc123",
        )
        check(
            "validate share/reel URL",
            validate_instagram_url(
                "https://www.instagram.com/share/reel/BAx-1_y/"
            )
            == "https://www.instagram.com/share/reel/BAx-1_y",
        )
        expect_value_error(
            "reject foreign host",
            lambda: validate_instagram_url("https://evil.example/reel/ABC123"),
        )
        expect_value_error(
            "reject suffix-confusion host",
            lambda: validate_instagram_url(
                "https://www.instagram.com.evil.example/reel/ABC123"
            ),
        )
        expect_value_error(
            "reject credentials",
            lambda: validate_instagram_url(
                "https://user:pass@www.instagram.com/reel/ABC123"
            ),
        )
        expect_value_error(
            "reject non-standard port",
            lambda: validate_instagram_url(
                "https://www.instagram.com:444/reel/ABC123"
            ),
        )
        expect_value_error(
            "reject non-reel path",
            lambda: validate_instagram_url(
                "https://www.instagram.com/accounts/login/"
            ),
        )
        expect_value_error(
            "reject traversal",
            lambda: validate_instagram_url(
                "https://www.instagram.com/reel/../x"
            ),
        )
        expect_value_error(
            "reject ftp",
            lambda: validate_instagram_url("ftp://www.instagram.com/reel/ABC123"),
        )

        check("sanitize filename", "/" not in sanitize_filename("../../etc/passwd"))
        check("human_bytes 1024", human_bytes(1024) == "1.0 KB")
        check("human_eta", human_eta(65) == "01:05")
        check("progress bar bounds", len(progress_bar(50)) == 12)

        check("ffmpeg", shutil.which("ffmpeg") is not None)
        check("ffprobe", shutil.which("ffprobe") is not None)
        cb_ok, cb_val = check_cbgram_import()
        check("cbgram import", cb_ok, cb_val)
        crypto_ok, crypto_val = check_cbcrypto()
        check("cbcrypto", crypto_ok, crypto_val)
        check("yt-dlp", bool(getattr(yt_dlp.version, "__version__", "")))

        with tempfile.TemporaryDirectory(prefix="reels-selftest-") as tmp:
            root = Path(tmp)
            env = {
                "BOT_TOKEN": "123456789:" + "A" * 35,
                "API_ID": "123456",
                "API_HASH": "a" * 32,
                "ADMIN_IDS": "123456789",
                "ALLOWED_USER_IDS": "",
                "DATA_DIR": str(root / "data"),
                "DOWNLOAD_DIR": str(root / "data" / "downloads"),
                "SESSION_DIR": str(root / "data" / "sessions"),
                "DATABASE_PATH": str(root / "data" / "database" / "bot.db"),
                "LOG_DIR": str(root / "data" / "logs"),
                "MAX_FILE_SIZE_MB": "1900",
                "MAX_CONCURRENT_DOWNLOADS": "2",
                "MAX_CONCURRENT_UPLOADS": "2",
                "DOWNLOAD_TIMEOUT": "600",
                "UPLOAD_TIMEOUT": "1800",
                "KEEP_FILES": "false",
                "AUTO_CLEANUP": "true",
                "LOG_LEVEL": "INFO",
            }
            with patch.dict(os.environ, env, clear=False):
                cfg = load_config()
                check("config bot token", cfg.bot_token.startswith("123456789:"))
                check("config api id", cfg.api_id == 123456)
                check("config admin id", 123456789 in cfg.admin_ids)
                check(
                    "config dirs created",
                    cfg.download_dir.is_dir() and cfg.log_dir.is_dir(),
                )
    except Exception as exc:  # FIX: close the try/except so the module parses
        print(f"[FAIL] selftest setup error: {type(exc).__name__}: {exc}")
        return 1

    failed = [item for item in results if not item[1]]
    for name, passed, detail in results:
        suffix = f" — {detail}" if detail else ""
        print(f"[{'PASS' if passed else 'FAIL'}] {name}{suffix}")

    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed.")
    if failed:
        print("Selftest FAILED.")
        return 1
    print("Selftest PASSED (offline checks only; no Telegram/Instagram network test).")
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
async def async_main() -> int:
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        return 2

    setup_logging(cfg)
    logger.info("Starting %s", cfg.bot_name)

    if CBGRAM_IMPORT_ERROR is not None:
        message = (
            "CBGram could not be imported.\n"
            f"Reason: {type(CBGRAM_IMPORT_ERROR).__name__}: {CBGRAM_IMPORT_ERROR}\n\n"
            "CBCrypto requires a compatible wheel (Linux x86-64, glibc >= 2.28) "
            "or a Rust >= 1.70 build. Install the pinned requirements or rebuild "
            "CBCrypto for this platform."
        )
        print(message, file=sys.stderr)
        logger.critical(message)
        return 1

    resources = ResourceManager(cfg)

    ffmpeg_ok, ffmpeg_value = await asyncio.to_thread(check_ffmpeg)
    ffprobe_ok, ffprobe_value = await asyncio.to_thread(check_ffprobe)
    cbgram_ok, cbgram_value = check_cbgram_import()
    crypto_ok, crypto_value = check_cbcrypto()
    storage_ok, storage_value = check_storage(cfg)
    network_ok, network_value = await asyncio.to_thread(check_network)

    preflight = [
        Check(ffmpeg_ok, "FFmpeg", ffmpeg_value),
        Check(ffprobe_ok, "FFprobe", ffprobe_value),
        Check(cbgram_ok, "CBGram", cbgram_value),
        Check(crypto_ok, "CBCrypto", crypto_value),
        Check(storage_ok, "Storage", storage_value),
        Check(network_ok, "Network", network_value),
    ]
    if not all(item.ok for item in preflight):
        print("Preflight failed:", file=sys.stderr)
        for item in preflight:
            print(f"[{'OK' if item.ok else 'FAIL'}] {item.label}: {item.value}", file=sys.stderr)
        return 1

    db = StatsDB(cfg.database_path)
    try:
        await db.connect()
    except Exception as exc:
        print(f"Database initialization failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        logger.exception("Database initialization failed")
        return 1

    try:
        removed = await asyncio.to_thread(
            purge_stale, cfg.download_dir, 24 * 3600
        )
        if removed:
            logger.info("Startup cleanup removed %s stale job directories", removed)
    except Exception:
        logger.exception("Startup cleanup failed")

    ctx = BotContext(
        cfg=cfg,
        resources=resources,
        db=db,
        tasks=TaskManager(resources.download_limit, resources.upload_limit),
        start_time=time.time(),
    )

    app = build_client(cfg, resources)
    register_handlers(app, ctx)

    try:
        await asyncio.wait_for(app.start(), timeout=90)
    except Exception as exc:
        logger.exception("CBGram client failed to start")
        print(f"Telegram startup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        with contextlib.suppress(Exception):
            await app.stop()
        await db.close()
        return 1

    await asyncio.to_thread(secure_session_files, cfg.session_dir)

    telegram_ok = True
    telegram_value = "connected"
    try:
        me = await asyncio.wait_for(app.get_me(), timeout=20)
        username = getattr(me, "username", None)
        telegram_value = f"connected (@{username})" if username else "connected (bot)"
    except Exception:
        telegram_value = "connected (profile unavailable)"

    commands = [
        BotCommand("start", "Start the bot"),
        BotCommand("help", "How to use this bot"),
        BotCommand("settings", "Your settings"),
        BotCommand("stats", "Statistics"),
        BotCommand("cancel", "Cancel your active download"),
        BotCommand("id", "Show your Telegram ID"),
    ]
    try:
        await asyncio.wait_for(app.set_bot_commands(commands), timeout=20)
        logger.info("Bot commands registered")
    except Exception:
        logger.exception("set_bot_commands failed")

    checks = await collect_checks(cfg, resources, telegram_ok, telegram_value)
    ready = print_report(checks, resources)

    if not ready:
        logger.critical("Required runtime checks failed; shutting down")
        with contextlib.suppress(Exception):
            await app.stop()
        await db.close()
        return 1

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    background: list[asyncio.Task] = [asyncio.create_task(heartbeat_loop(cfg))]
    if cfg.auto_cleanup:
        background.append(asyncio.create_task(cleanup_loop(ctx)))

    logger.info("Bot is running. Press Ctrl+C or send SIGTERM to stop.")

    try:
        await stop_event.wait()
    except asyncio.CancelledError:
        pass

    logger.info("Shutdown requested; stopping background tasks")
    for task in background:
        task.cancel()
    await asyncio.gather(*background, return_exceptions=True)

    await ctx.tasks.shutdown()

    with contextlib.suppress(Exception):
        await asyncio.wait_for(app.stop(), timeout=25)

    await db.close()
    logger.info("Shutdown complete")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return run_selftest()
    if "--version" in sys.argv:
        print("instagram-reels-bot 1.0")
        return 0
    try:
        return asyncio.run(async_main())
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
