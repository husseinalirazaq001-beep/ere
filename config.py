"""Central configuration for the streaming platform.

Secrets are loaded from environment variables or generated into data/settings at first
boot. Media, cache and JSON data live outside Flask's public static directory.
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("STREAM_DATA_DIR", BASE_DIR / "data")).resolve()
MEDIA_DIR = Path(os.getenv("STREAM_MEDIA_DIR", BASE_DIR / "storage" / "media")).resolve()
CACHE_DIR = Path(os.getenv("STREAM_CACHE_DIR", BASE_DIR / "storage" / "cache")).resolve()
TRANSCODE_DIR = Path(os.getenv("STREAM_TRANSCODE_DIR", BASE_DIR / "storage" / "transcodes")).resolve()

HOST = os.getenv("STREAM_HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", os.getenv("STREAM_PORT", "8000")))
DEBUG = os.getenv("STREAM_DEBUG", "0") == "1"
COOKIE_SECURE = os.getenv("STREAM_COOKIE_SECURE", "0") == "1"
TRUST_PROXY = os.getenv("STREAM_TRUST_PROXY", "1") == "1"
TMDB_BASE_URL = "https://api.themoviedb.org/3"
TMDB_IMAGE_URL = "https://image.tmdb.org/t/p"
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")

DATA_DOMAINS = (
    "settings", "library", "movies", "series", "episodes", "sources",
    "sources/files", "users", "sessions", "storage", "cache", "jobs",
    "statistics", "metadata", "logs", "skip_intro", "backups",
)

DEFAULT_SETTINGS = {
    "platform_name": "سينما بلس",
    "tagline": "قصص تستحق المشاهدة",
    "language": "ar",
    "session_hours": 720,
    "playback_token_minutes": 20,
    "bind_playback_ip": False,
    "max_active_streams": 1,
    "stream_conflict_policy": "terminate_old",
    "login_rate_limit": 8,
    "api_rate_limit": 180,
    "playback_rate_limit": 240,
    "video_extensions": ["mkv", "mp4", "webm", "avi", "mov", "m4v"],
    "subtitle_extensions": ["srt", "vtt"],
    "transcode_mode": "balanced",
    "max_concurrent_transcodes": 1,
    "cpu_transcode_limit": 85,
    "instant_start_minutes": 3,
    "instant_start_max_mb": 250,
    "cache_policy": "smart_hybrid",
    "cache_quotas_gb": {
        "active": 20,
        "instant": 30,
        "compatibility": 40,
        "remote": 30,
        "temporary": 10,
    },
    "tmdb_language": "ar-SA",
    "tmdb_api_key": "",
    "skip_intro_api_url": "",
    "allowed_source_roots": [str(MEDIA_DIR)],
}

ROLE_PERMISSIONS = {
    "super_admin": ["*"],
    "content_manager": ["library.read", "library.write", "sources.manage", "tmdb.manage", "jobs.read"],
    "storage_manager": ["storage.manage", "cache.manage", "monitor.read", "jobs.read", "logs.read"],
    "viewer": ["watch", "profile.write"],
}
