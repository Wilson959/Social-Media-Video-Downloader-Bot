from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path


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
    bot_name: str = "Instagram_Reels_Bot"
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
            bot_name=(os.getenv("BOT_NAME") or "Instagram_Reels_Bot").strip(),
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
    storage_status = f"ok ({free_gib:.2f} GiB free, disk_mount={'yes' if render_env.persistent_disk_present else 'unverified'})"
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
    
