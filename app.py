from __future__ import annotations

"""Production-oriented, JSON-backed Arabic streaming platform.

The project intentionally keeps most backend services in one module. The boundaries are
classes (JSON store, jobs, storage, cache, media, auth), not dozens of tiny files.
"""

import base64
import concurrent.futures
import contextlib
import copy
import datetime as dt
import ftplib
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import posixpath
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from collections import defaultdict, deque
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterable

import psutil
import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import (
    Flask, Response, abort, g, jsonify, make_response, redirect, render_template,
    request, send_file, url_for,
)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import config

try:
    import paramiko
except ImportError:  # SFTP endpoints return a useful error until the optional package is installed.
    paramiko = None

UTC = dt.timezone.utc
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
VIDEO_PATTERN = re.compile(r"\.(mkv|mp4|webm|avi|mov|m4v)$", re.I)
EPISODE_PATTERNS = [
    re.compile(r"S(?P<season>\d{1,3})[ ._-]*E(?P<episode>\d{1,4})", re.I),
    re.compile(r"(?P<season>\d{1,3})x(?P<episode>\d{1,4})", re.I),
    re.compile(r"Season[ ._-]*(?P<season>\d{1,3}).*?(?:Episode|Ep)[ ._-]*(?P<episode>\d{1,4})", re.I),
]
MOVIE_YEAR = re.compile(r"(?:19|20)\d{2}")


def now_iso() -> str:
    return dt.datetime.now(UTC).isoformat()


def parse_iso(value: str | None) -> dt.datetime:
    try:
        return dt.datetime.fromisoformat(value or "")
    except (TypeError, ValueError):
        return dt.datetime.fromtimestamp(0, UTC)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def json_error(message: str, status: int = 400, code: str = "bad_request", **extra: Any):
    payload = {"ok": False, "error": {"code": code, "message": message}}
    payload["error"].update(extra)
    return jsonify(payload), status


# --------------------------------------------------------------------------------------
# Atomic sharded JSON persistence
# --------------------------------------------------------------------------------------
class JSONStore:
    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.RLock()
        self._all_cache: dict[str, list[dict[str, Any]]] = {}
        root.mkdir(parents=True, exist_ok=True)
        for domain in config.DATA_DOMAINS:
            (root / domain).mkdir(parents=True, exist_ok=True)

    def _path(self, domain: str, key: str) -> Path:
        if domain not in config.DATA_DOMAINS or not ID_RE.fullmatch(str(key)):
            raise ValueError("Unsafe JSON path")
        return self.root / domain / f"{key}.json"

    def read(self, domain: str, key: str, default: Any = None) -> Any:
        if domain not in config.DATA_DOMAINS or not ID_RE.fullmatch(str(key)):
            return default
        path = self._path(domain, key)
        with self.lock:
            try:
                with path.open("r", encoding="utf-8") as handle:
                    return json.load(handle)
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                return default

    def write(self, domain: str, key: str, value: Any) -> Any:
        path = self._path(domain, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            fd, tmp_name = tempfile.mkstemp(prefix=f".{key}-", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(value, handle, ensure_ascii=False, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, path)
                self._all_cache.pop(domain, None)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_name)
        return value

    def delete(self, domain: str, key: str) -> bool:
        with self.lock:
            try:
                self._path(domain, key).unlink()
                self._all_cache.pop(domain, None)
                return True
            except FileNotFoundError:
                return False

    def all(self, domain: str) -> list[dict[str, Any]]:
        if domain not in config.DATA_DOMAINS:
            raise ValueError("Unknown data domain")
        result: list[dict[str, Any]] = []
        with self.lock:
            if domain in self._all_cache:
                return copy.deepcopy(self._all_cache[domain])
            for path in sorted((self.root / domain).glob("*.json")):
                try:
                    item = json.loads(path.read_text("utf-8"))
                    if isinstance(item, dict):
                        result.append(item)
                except (OSError, json.JSONDecodeError):
                    continue
            self._all_cache[domain] = result
        return copy.deepcopy(result)

    def patch(self, domain: str, key: str, changes: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            item = self.read(domain, key, {}) or {}
            item.update(changes)
            return self.write(domain, key, item)


STORE = JSONStore(config.DATA_DIR)


def _persistent_secret(filename: str, length: int = 48) -> bytes:
    path = config.DATA_DIR / "settings" / filename
    if path.exists():
        return path.read_bytes().strip()
    value = secrets.token_urlsafe(length).encode()
    path.write_bytes(value)
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return value


APP_SECRET = os.getenv("STREAM_SECRET_KEY", "").encode() or _persistent_secret("secret.key")
FERNET_FILE = config.DATA_DIR / "settings" / "credentials.key"
if FERNET_FILE.exists():
    FERNET_KEY = FERNET_FILE.read_bytes().strip()
else:
    FERNET_KEY = Fernet.generate_key()
    FERNET_FILE.write_bytes(FERNET_KEY)
    with contextlib.suppress(OSError):
        FERNET_FILE.chmod(0o600)
CIPHER = Fernet(FERNET_KEY)
SIGNER = URLSafeTimedSerializer(APP_SECRET, salt="playback-v1")


def encrypt_secret(value: str) -> str:
    return CIPHER.encrypt(value.encode()).decode() if value else ""


def decrypt_secret(value: str) -> str:
    try:
        return CIPHER.decrypt((value or "").encode()).decode() if value else ""
    except (InvalidToken, ValueError):
        return ""


def load_settings() -> dict[str, Any]:
    saved = STORE.read("settings", "app", {}) or {}
    merged = {**config.DEFAULT_SETTINGS, **saved}
    merged["cache_quotas_gb"] = {**config.DEFAULT_SETTINGS["cache_quotas_gb"], **saved.get("cache_quotas_gb", {})}
    STORE.write("settings", "app", merged)
    return merged


SETTINGS = load_settings()


def log_event(category: str, level: str, message: str, **details: Any) -> None:
    category = category.lower() if category.lower() in {
        "system", "streaming", "storage", "cache", "source", "transcoding", "security", "users"
    } else "system"
    event = {
        "id": new_id("log"), "time": now_iso(), "category": category,
        "level": level.upper(), "message": message, "details": details,
    }
    day = dt.datetime.now(UTC).strftime("%Y-%m-%d")
    path = config.DATA_DIR / "logs" / f"{day}-{category}.jsonl"
    with STORE.lock, path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def recent_logs(limit: int = 100, category: str | None = None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    paths = sorted((config.DATA_DIR / "logs").glob(f"*-{category}.jsonl" if category else "*.jsonl"), reverse=True)
    for path in paths[:12]:
        with contextlib.suppress(OSError, json.JSONDecodeError):
            for line in path.read_text("utf-8").splitlines():
                events.append(json.loads(line))
    return sorted(events, key=lambda x: x.get("time", ""), reverse=True)[:limit]


# --------------------------------------------------------------------------------------
# Authentication, authorization and request rate limits
# --------------------------------------------------------------------------------------
class RateLimiter:
    def __init__(self):
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str, limit: int, window: int = 60) -> bool:
        current = time.time()
        with self.lock:
            bucket = self.hits[key]
            while bucket and bucket[0] < current - window:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(current)
            return True


LIMITER = RateLimiter()
ROLE_PERMISSIONS = config.ROLE_PERMISSIONS


def client_ip() -> str:
    return request.remote_addr or "unknown"


def rate_limit(group: str, setting: str):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            limit = int(SETTINGS.get(setting, 120))
            identity = getattr(g, "user", None)
            key = f"{group}:{identity.get('id') if identity else client_ip()}"
            if not LIMITER.allow(key, limit):
                log_event("security", "warning", "Rate limit exceeded", group=group, ip=client_ip())
                return json_error("طلبات كثيرة. حاول بعد قليل.", 429, "rate_limited")
            return fn(*args, **kwargs)
        return wrapped
    return decorator


def has_permission(user: dict[str, Any] | None, permission: str) -> bool:
    if not user or not user.get("enabled", True):
        return False
    permissions = ROLE_PERMISSIONS.get(user.get("role", "viewer"), [])
    return "*" in permissions or permission in permissions


def require_auth(permission: str | None = None):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not g.user:
                return json_error("يلزم تسجيل الدخول.", 401, "authentication_required")
            if permission and not has_permission(g.user, permission):
                return json_error("ليس لديك صلاحية لهذه العملية.", 403, "forbidden")
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                csrf = request.headers.get("X-CSRF-Token", "")
                if not g.session or not hmac.compare_digest(csrf, g.session.get("csrf", "")):
                    return json_error("رمز حماية الطلب غير صالح.", 403, "csrf_failed")
            return fn(*args, **kwargs)
        return wrapped
    return decorator


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {k: user.get(k) for k in ("id", "username", "display_name", "avatar", "role", "created_at")}


# --------------------------------------------------------------------------------------
# Background jobs
# --------------------------------------------------------------------------------------
class JobManager:
    def __init__(self):
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="stream-job")
        self.handlers: dict[str, Callable[..., Any]] = {}
        for stale in STORE.all("jobs"):
            if stale.get("status") in {"queued", "running"}:
                STORE.patch("jobs", stale["id"], {"status": "failed", "message": "توقفت المهمة بسبب إعادة تشغيل الخدمة", "finished_at": now_iso()})

    def register(self, name: str, fn: Callable[..., Any]) -> None:
        self.handlers[name] = fn

    def enqueue(self, kind: str, payload: dict[str, Any], priority: str = "normal") -> dict[str, Any]:
        if kind not in self.handlers:
            raise ValueError(f"Unknown job type: {kind}")
        job = {
            "id": new_id("job"), "kind": kind, "payload": payload, "priority": priority,
            "status": "queued", "progress": 0, "message": "بانتظار التنفيذ",
            "created_at": now_iso(), "started_at": None, "finished_at": None,
        }
        STORE.write("jobs", job["id"], job)
        self.pool.submit(self._run, job["id"])
        return job

    def _run(self, job_id: str) -> None:
        job = STORE.read("jobs", job_id)
        if not job:
            return
        job.update(status="running", started_at=now_iso(), message="قيد التنفيذ")
        STORE.write("jobs", job_id, job)
        try:
            result = self.handlers[job["kind"]](job_id, **job.get("payload", {}))
            job = STORE.read("jobs", job_id, job)
            job.update(status="completed", progress=100, message="اكتمل", result=result, finished_at=now_iso())
            STORE.write("jobs", job_id, job)
        except Exception as exc:  # boundary: persist a clean failure, details only in admin log
            job = STORE.read("jobs", job_id, job)
            job.update(status="failed", message=str(exc)[:300], finished_at=now_iso())
            STORE.write("jobs", job_id, job)
            log_event("system", "error", "Background job failed", job_id=job_id, kind=job.get("kind"), error=str(exc))

    def progress(self, job_id: str, percent: int, message: str) -> None:
        STORE.patch("jobs", job_id, {"progress": max(0, min(100, percent)), "message": message})


JOBS = JobManager()


# --------------------------------------------------------------------------------------
# FTP/SFTP and local storage manager
# --------------------------------------------------------------------------------------
def validate_storage(data: dict[str, Any]) -> dict[str, Any]:
    protocol = str(data.get("protocol", "")).upper()
    if protocol not in {"FTP", "SFTP", "LOCAL"}:
        raise ValueError("البروتوكول يجب أن يكون FTP أو SFTP أو LOCAL")
    host = str(data.get("host", "")).strip()
    if protocol != "LOCAL":
        if not host or "://" in host or len(host) > 253 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", host):
            raise ValueError("أدخل IP أو Domain صالحاً بدون protocol")
    port = int(data.get("port") or (22 if protocol == "SFTP" else 21))
    if not 1 <= port <= 65535:
        raise ValueError("Port غير صالح")
    remote_path = str(data.get("remote_path") or "/").strip()
    if "\x00" in remote_path:
        raise ValueError("Remote Path غير صالح")
    priority = max(1, min(999, int(data.get("priority", 100))))
    purpose = str(data.get("purpose", "secondary")).lower()
    if purpose not in {"primary", "secondary", "backup", "cold_storage", "overflow", "streaming_source"}:
        raise ValueError("وظيفة التخزين غير صالحة")
    return {
        "name": str(data.get("name", "")).strip()[:80] or "Storage",
        "protocol": protocol, "host": host, "port": port,
        "username": str(data.get("username", ""))[:128],
        "password": str(data.get("password", "")), "remote_path": remote_path,
        "enabled": bool(data.get("enabled", True)), "priority": priority, "purpose": purpose,
    }


def storage_public(item: dict[str, Any]) -> dict[str, Any]:
    clean = dict(item)
    clean.pop("password_enc", None)
    clean["password_set"] = bool(item.get("password_enc"))
    clean.pop("password", None)
    return clean


def _storage_connection_test(raw: dict[str, Any], check_write: bool = True) -> dict[str, Any]:
    cfg = validate_storage(raw)
    started = time.perf_counter()
    result = {"status": "unavailable", "connected": False, "readable": False, "writable": False,
              "total": None, "used": None, "free": None, "latency_ms": None, "message": "Unavailable"}
    password = cfg["password"]
    try:
        if cfg["protocol"] == "LOCAL":
            root = Path(cfg["remote_path"]).expanduser().resolve()
            if not root.is_dir():
                raise FileNotFoundError("Path Not Found")
            result["readable"] = os.access(root, os.R_OK)
            result["writable"] = os.access(root, os.W_OK)
            usage = shutil.disk_usage(root)
            result.update(total=usage.total, used=usage.used, free=usage.free)
        elif cfg["protocol"] == "FTP":
            ftp = ftplib.FTP()
            ftp.connect(cfg["host"], cfg["port"], timeout=10)
            ftp.login(cfg["username"], password)
            ftp.cwd(cfg["remote_path"])
            ftp.nlst()
            result["readable"] = True
            if check_write:
                marker = f".stream-test-{secrets.token_hex(5)}"
                from io import BytesIO
                ftp.storbinary(f"STOR {marker}", BytesIO(b""))
                ftp.delete(marker)
                result["writable"] = True
            ftp.quit()
        else:
            if paramiko is None:
                raise RuntimeError("SFTP support requires paramiko")
            transport = paramiko.Transport((cfg["host"], cfg["port"]))
            transport.banner_timeout = 10
            transport.connect(username=cfg["username"], password=password)
            sftp = paramiko.SFTPClient.from_transport(transport)
            sftp.listdir(cfg["remote_path"])
            result["readable"] = True
            if check_write:
                marker = posixpath.join(cfg["remote_path"], f".stream-test-{secrets.token_hex(5)}")
                with sftp.file(marker, "w") as handle:
                    handle.write(b"")
                sftp.remove(marker)
                result["writable"] = True
            with contextlib.suppress(Exception):
                stat = sftp.statvfs(cfg["remote_path"])
                result["total"] = stat.f_frsize * stat.f_blocks
                result["free"] = stat.f_frsize * stat.f_bavail
                result["used"] = result["total"] - result["free"]
            sftp.close()
            transport.close()
        if not result["readable"]:
            raise PermissionError("Permission Denied")
        result.update(status="connected", connected=True, message="Connected")
    except ftplib.error_perm as exc:
        text = str(exc)
        result.update(status="authentication_failed" if text.startswith("530") else "permission_denied",
                      message="Authentication Failed" if text.startswith("530") else "Permission Denied")
    except (socket.timeout, TimeoutError):
        result.update(status="timeout", message="Timeout")
    except FileNotFoundError:
        result.update(status="path_not_found", message="Path Not Found")
    except PermissionError:
        result.update(status="permission_denied", message="Permission Denied")
    except Exception as exc:
        text = str(exc).lower()
        status = "authentication_failed" if "auth" in text else "path_not_found" if "no such file" in text else "unavailable"
        result.update(status=status, message={"authentication_failed": "Authentication Failed", "path_not_found": "Path Not Found"}.get(status, "Unavailable"), technical=str(exc)[:180])
    result["latency_ms"] = round((time.perf_counter() - started) * 1000)
    return result


def ordered_storages(purposes: set[str] | None = None, include_disabled: bool = False) -> list[dict[str, Any]]:
    items = [x for x in STORE.all("storage") if include_disabled or x.get("enabled", True)]
    for item in items:
        if item.get("protocol") == "LOCAL":
            with contextlib.suppress(OSError):
                usage = shutil.disk_usage(Path(item.get("remote_path", config.MEDIA_DIR)))
                item.update(total=usage.total, used=usage.used, free=usage.free, status="online")
    if purposes:
        items = [x for x in items if x.get("purpose") in purposes]
    return sorted(items, key=lambda x: (int(x.get("priority", 999)), x.get("name", "")))


def storage_cfg(item: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(item)
    cfg["password"] = decrypt_secret(item.get("password_enc", ""))
    return cfg


def secure_remote_join(root: str, child: str) -> str:
    root_norm = posixpath.normpath("/" + root.lstrip("/"))
    joined = posixpath.normpath(posixpath.join(root_norm, child.lstrip("/")))
    if joined != root_norm and not joined.startswith(root_norm.rstrip("/") + "/"):
        raise ValueError("Unsafe remote path")
    return joined


# --------------------------------------------------------------------------------------
# Smart cache, mapping resolution and media pipeline
# --------------------------------------------------------------------------------------
class CacheManager:
    kinds = {"active", "instant", "compatibility", "remote", "temporary"}

    def path(self, kind: str, key: str, suffix: str = ".bin") -> Path:
        if kind not in self.kinds or not ID_RE.fullmatch(key):
            raise ValueError("Unsafe cache key")
        path = config.CACHE_DIR / kind / f"{key}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def touch(self, key: str, kind: str, path: Path, content_id: str, pinned: bool = False) -> dict[str, Any]:
        previous = STORE.read("cache", key, {}) or {}
        size = 0
        if path.is_dir():
            size = sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
        elif path.exists():
            size = path.stat().st_size
        item = {
            **previous, "id": key, "kind": kind, "path": str(path), "content_id": content_id,
            "size": size, "last_used": now_iso(),
            "created_at": previous.get("created_at", now_iso()), "hits": int(previous.get("hits", 0)) + 1,
            "pinned": pinned or bool(previous.get("pinned")), "priority": previous.get("priority", 50),
        }
        STORE.write("cache", key, item)
        return item

    def stats(self) -> dict[str, Any]:
        entries = STORE.all("cache")
        grouped = {kind: {"size": 0, "entries": 0, "quota": int(SETTINGS["cache_quotas_gb"].get(kind, 0) * 1024**3)} for kind in self.kinds}
        for item in entries:
            kind = item.get("kind")
            if kind in grouped:
                grouped[kind]["size"] += int(item.get("size", 0))
                grouped[kind]["entries"] += 1
        hits = sum(int(x.get("hits", 0)) for x in entries)
        misses = int((STORE.read("statistics", "cache", {}) or {}).get("misses", 0))
        return {"groups": grouped, "hits": hits, "misses": misses, "hit_rate": round(hits * 100 / max(1, hits + misses), 1), "policy": SETTINGS["cache_policy"]}

    def miss(self) -> None:
        stats = STORE.read("statistics", "cache", {}) or {}
        STORE.write("statistics", "cache", {**stats, "misses": int(stats.get("misses", 0)) + 1})

    def evict(self, kind: str, target_bytes: int = 0, force: bool = False) -> dict[str, Any]:
        entries = [x for x in STORE.all("cache") if x.get("kind") == kind and not x.get("pinned")]
        quota = int(SETTINGS["cache_quotas_gb"].get(kind, 0) * 1024**3)
        total = sum(int(x.get("size", 0)) for x in entries)
        need = target_bytes or max(0, total - quota)
        # Hybrid score: old, low-frequency and low-priority entries are evicted first.
        entries.sort(key=lambda x: (int(x.get("priority", 50)), int(x.get("hits", 0)), parse_iso(x.get("last_used")).timestamp()))
        removed = freed = 0
        for item in entries:
            if freed >= need and not force:
                break
            path = Path(item.get("path", ""))
            with contextlib.suppress(OSError):
                if path.is_dir(): shutil.rmtree(path)
                else: path.unlink()
            freed += int(item.get("size", 0)); removed += 1
            STORE.delete("cache", item["id"])
        log_event("cache", "info", "Cache cleanup", kind=kind, removed=removed, freed=freed)
        return {"removed": removed, "freed": freed}


CACHE = CacheManager()
TRANSCODE_SEMAPHORE = threading.BoundedSemaphore(value=max(1, int(SETTINGS["max_concurrent_transcodes"])))


def resolve_mapping(content_id: str) -> tuple[dict[str, Any] | None, Path | None, str | None]:
    mappings = [x for x in STORE.all("sources/files") if x.get("content_id") == content_id and x.get("published", True)]
    mappings.sort(key=lambda x: (not x.get("primary", False), int(x.get("priority", 999))))
    for mapping in mappings:
        if mapping.get("local_path"):
            path = Path(mapping["local_path"]).resolve()
            if path.is_file():
                return mapping, path, None
            log_event("storage", "warning", "Primary file missing; trying fallback", mapping_id=mapping.get("id"), content_id=content_id)
        storage_id = mapping.get("storage_id")
        storage = STORE.read("storage", storage_id) if storage_id else None
        if not storage or not storage.get("enabled", True):
            if storage_id: log_event("storage", "warning", "Storage unavailable; trying fallback", storage_id=storage_id, mapping_id=mapping.get("id"))
            continue
        remote_key = hashlib.sha256(f"{storage_id}:{mapping.get('remote_path')}".encode()).hexdigest()[:32]
        cached = CACHE.path("remote", remote_key, Path(mapping.get("remote_path", "media.bin")).suffix or ".bin")
        if cached.is_file():
            CACHE.touch(remote_key, "remote", cached, content_id)
            return mapping, cached, storage_id
        CACHE.miss()
        existing = next((j for j in STORE.all("jobs") if j.get("kind") == "remote_download" and j.get("payload", {}).get("mapping_id") == mapping["id"] and j.get("status") in {"queued", "running"}), None)
        if not existing:
            JOBS.enqueue("remote_download", {"mapping_id": mapping["id"]})
        return mapping, None, storage_id
    return None, None, None


def probe_media(path: Path) -> dict[str, Any]:
    command = [config.FFPROBE_BIN, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=30, check=True)
        raw = json.loads(proc.stdout)
        video = next((x for x in raw.get("streams", []) if x.get("codec_type") == "video"), {})
        audio = [x for x in raw.get("streams", []) if x.get("codec_type") == "audio"]
        subtitles = [x for x in raw.get("streams", []) if x.get("codec_type") == "subtitle"]
        return {
            "duration": float(raw.get("format", {}).get("duration", 0) or 0),
            "size": int(raw.get("format", {}).get("size", path.stat().st_size) or 0),
            "container": (raw.get("format", {}).get("format_name", "").split(",")[0]),
            "video_codec": video.get("codec_name"), "width": video.get("width"), "height": video.get("height"),
            "audio_tracks": [{"index": x.get("index"), "codec": x.get("codec_name"), "language": x.get("tags", {}).get("language", "und")} for x in audio],
            "subtitle_tracks": [{"index": x.get("index"), "codec": x.get("codec_name"), "language": x.get("tags", {}).get("language", "und")} for x in subtitles],
        }
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return {"duration": 0, "size": path.stat().st_size if path.exists() else 0, "probe_error": str(exc)[:160]}


def choose_pipeline(media: dict[str, Any], capabilities: dict[str, Any]) -> str:
    video = (media.get("video_codec") or "").lower()
    audio = ((media.get("audio_tracks") or [{}])[0].get("codec") or "").lower()
    container = (media.get("container") or "").lower()
    if container in {"mov", "m4a", "3gp", "3g2", "mj2"}: container = "mp4"
    video_supported = video in set(capabilities.get("video", ["h264", "hevc", "vp9", "av1"]))
    audio_supported = audio in set(capabilities.get("audio", ["aac", "mp3", "opus", "ac3"]))
    container_supported = container in set(capabilities.get("containers", ["mp4", "webm", "matroska,mkv", "matroska"]))
    if video_supported and audio_supported and container_supported:
        return "direct_play"
    if video_supported and audio_supported:
        return "remux" if video in {"h264", "hevc"} else "video_transcode"
    if video_supported:
        return "audio_transcode" if video in {"h264", "hevc"} else "video_transcode"
    return "video_transcode"


def download_remote_job(job_id: str, mapping_id: str) -> dict[str, Any]:
    mapping = STORE.read("sources/files", mapping_id)
    if not mapping:
        raise RuntimeError("Mapping not found")
    storage = STORE.read("storage", mapping.get("storage_id"))
    if not storage:
        raise RuntimeError("Storage not found")
    cfg = storage_cfg(storage)
    remote = secure_remote_join(cfg["remote_path"], mapping["remote_path"])
    key = hashlib.sha256(f"{storage['id']}:{mapping['remote_path']}".encode()).hexdigest()[:32]
    destination = CACHE.path("remote", key, Path(mapping["remote_path"]).suffix or ".bin")
    temp = destination.with_suffix(destination.suffix + ".part")
    JOBS.progress(job_id, 10, "الاتصال بالتخزين الخارجي")
    try:
        if cfg["protocol"] == "SFTP":
            if paramiko is None: raise RuntimeError("SFTP support requires paramiko")
            transport = paramiko.Transport((cfg["host"], cfg["port"]))
            transport.connect(username=cfg["username"], password=cfg["password"])
            sftp = paramiko.SFTPClient.from_transport(transport)
            sftp.get(remote, str(temp)); sftp.close(); transport.close()
        elif cfg["protocol"] == "FTP":
            ftp = ftplib.FTP(); ftp.connect(cfg["host"], cfg["port"], timeout=30)
            ftp.login(cfg["username"], cfg["password"])
            with temp.open("wb") as handle: ftp.retrbinary(f"RETR {remote}", handle.write)
            ftp.quit()
        else:
            source = Path(remote)
            shutil.copy2(source, temp)
        os.replace(temp, destination)
        CACHE.touch(key, "remote", destination, mapping["content_id"])
        CACHE.evict("remote")
        log_event("storage", "info", "Remote file cached", storage_id=storage["id"], mapping_id=mapping_id)
        return {"cached": True, "size": destination.stat().st_size}
    except Exception as exc:
        message = str(exc).lower()
        reason = "Remote File Missing" if "no such" in message or "550" in message else "Authentication Failed" if "auth" in message or "530" in message else "Timeout" if "timeout" in message else "Connection Failed"
        log_event("storage", "error", reason, storage_id=storage.get("id"), mapping_id=mapping_id, error=str(exc)[:180])
        raise
    finally:
        with contextlib.suppress(FileNotFoundError): temp.unlink()


def instant_start_job(job_id: str, mapping_id: str) -> dict[str, Any]:
    mapping = STORE.read("sources/files", mapping_id)
    if not mapping: raise RuntimeError("Mapping not found")
    _, source_path, _ = resolve_mapping(mapping.get("content_id", ""))
    if not source_path: raise RuntimeError("Source is not locally available yet")
    minutes = max(0, int(SETTINGS.get("instant_start_minutes", 3)))
    key = hashlib.sha256(f"instant:{mapping.get('fingerprint', mapping_id)}:{minutes}".encode()).hexdigest()[:32]
    destination = CACHE.path("instant", key, ".mkv")
    JOBS.progress(job_id, 10, "تجهيز بداية المحتوى")
    command = [config.FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source_path), "-t", str(minutes * 60),
               "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", str(destination)]
    proc = subprocess.run(command, capture_output=True, text=True, timeout=max(60, minutes * 90))
    if proc.returncode != 0: raise RuntimeError(f"Instant cache failed: {proc.stderr[-300:]}")
    maximum = int(SETTINGS.get("instant_start_max_mb", 250)) * 1024**2
    if destination.stat().st_size > maximum:
        destination.unlink(missing_ok=True)
        raise RuntimeError("Instant Start segment exceeds its size limit")
    CACHE.touch(key, "instant", destination, mapping["content_id"])
    CACHE.evict("instant")
    return {"size": destination.stat().st_size, "duration_limit": minutes * 60}


def transcode_job(job_id: str, mapping_id: str, cache_key: str, pipeline: str, seek: float = 0) -> dict[str, Any]:
    """Build a shared HLS compatibility rendition; segments become readable immediately."""
    mapping = STORE.read("sources/files", mapping_id)
    if not mapping:
        raise RuntimeError("Mapping not found")
    _, source_path, _ = resolve_mapping(mapping.get("content_id", ""))
    if not source_path:
        raise RuntimeError("Source is still being prepared")
    output_dir = config.CACHE_DIR / "compatibility" / cache_key
    output_dir.mkdir(parents=True, exist_ok=True)
    playlist = output_dir / "index.m3u8"
    mode = SETTINGS.get("transcode_mode", "balanced")
    presets = {"performance": ("ultrafast", "25"), "balanced": ("veryfast", "23"), "safe": ("faster", "24")}
    preset, crf = presets.get(mode, presets["balanced"])
    command = [config.FFMPEG_BIN, "-hide_banner", "-loglevel", "warning", "-y"]
    if seek and seek > 0:
        command += ["-ss", str(max(0, seek - 6))]
    command += ["-i", str(source_path), "-map", "0:v:0", "-map", "0:a:0?"]
    if pipeline == "remux":
        command += ["-c:v", "copy", "-c:a", "copy"]
    elif pipeline == "audio_transcode":
        command += ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k"]
    else:
        command += ["-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"]
    command += ["-f", "hls", "-hls_time", "6", "-hls_list_size", "0", "-hls_flags", "independent_segments+temp_file",
                "-hls_segment_filename", str(output_dir / "segment-%06d.ts"), str(playlist)]
    acquired = TRANSCODE_SEMAPHORE.acquire(timeout=180)
    if not acquired:
        raise RuntimeError("Transcoding queue timeout")
    try:
        while psutil.cpu_percent(interval=.2) >= float(SETTINGS.get("cpu_transcode_limit", 85)):
            JOBS.progress(job_id, 1, "بانتظار انخفاض استهلاك المعالج")
            time.sleep(3)
        JOBS.progress(job_id, 3, "بدأ تجهيز نسخة التوافق")
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        first_ready_logged = False
        while proc.poll() is None:
            segments = len(list(output_dir.glob("segment-*.ts")))
            if segments and not first_ready_logged:
                JOBS.progress(job_id, 8, "أصبح الجزء الأول جاهزاً للمشاهدة")
                first_ready_logged = True
            else:
                JOBS.progress(job_id, min(95, 5 + segments), f"تم تجهيز {segments} أجزاء")
            time.sleep(1)
        stderr = (proc.stderr.read() if proc.stderr else "")[-500:]
        if proc.returncode != 0 or not playlist.exists():
            raise RuntimeError(f"FFmpeg failed: {stderr or proc.returncode}")
        CACHE.touch(cache_key, "compatibility", output_dir, mapping["content_id"])
        CACHE.evict("compatibility")
        log_event("transcoding", "info", "Compatibility rendition completed", mapping_id=mapping_id, pipeline=pipeline)
        return {"playlist": "ready", "segments": len(list(output_dir.glob("segment-*.ts"))), "pipeline": pipeline}
    finally:
        TRANSCODE_SEMAPHORE.release()


JOBS.register("remote_download", download_remote_job)
JOBS.register("instant_start", instant_start_job)
JOBS.register("transcode", transcode_job)


# --------------------------------------------------------------------------------------
# Content/library/source services
# --------------------------------------------------------------------------------------
def detect_episode(name: str, parent: str = "") -> tuple[int | None, int | None]:
    text = f"{parent}/{name}"
    for pattern in EPISODE_PATTERNS:
        match = pattern.search(text)
        if match:
            return int(match.group("season")), int(match.group("episode"))
    ep = re.search(r"(?:Episode|Ep)[ ._-]*(\d{1,4})", text, re.I)
    season = re.search(r"Season[ ._-]*(\d{1,3})", parent, re.I)
    return (int(season.group(1)) if season else 1, int(ep.group(1))) if ep else (None, None)


def content_is_playable(item: dict[str, Any]) -> bool:
    target_ids = {item.get("id")}
    if item.get("type") == "series":
        target_ids = {episode.get("id") for episode in STORE.all("episodes") if episode.get("series_id") == item.get("id") and episode.get("published", True)}
    if not target_ids:
        return False
    for mapping in STORE.all("sources/files"):
        if mapping.get("content_id") not in target_ids or not mapping.get("published", True):
            continue
        if mapping.get("local_path") and Path(mapping["local_path"]).is_file():
            return True
        storage = STORE.read("storage", mapping.get("storage_id", ""), {}) or {}
        if mapping.get("remote_path") and storage.get("enabled", True):
            return True
    return False


def safe_content(item: dict[str, Any], include_episodes: bool = False) -> dict[str, Any]:
    allowed = {
        "id", "type", "title", "original_title", "description", "year", "release_date", "rating",
        "genres", "runtime", "poster", "backdrop", "logo", "cast", "director", "tmdb_id", "featured",
        "trending", "popular", "recently_added", "recommended", "seasons", "status", "created_at",
        "season_number", "episode_number", "series_id", "episode_count", "intro_start", "intro_end",
        "recap_start", "recap_end",
    }
    clean = {k: v for k, v in item.items() if k in allowed}
    clean["playable"] = content_is_playable(item)
    if item.get("type") == "series" and include_episodes:
        episodes = [safe_content(e) for e in STORE.all("episodes") if e.get("series_id") == item["id"] and e.get("published", True)]
        clean["episodes"] = sorted(episodes, key=lambda e: (e.get("season_number", 0), e.get("episode_number", 0)))
        clean["seasons"] = sorted({e.get("season_number") for e in episodes if e.get("season_number") is not None})
    return clean


def all_content() -> list[dict[str, Any]]:
    return [x for x in STORE.all("movies") + STORE.all("series") if x.get("published", True)]


def get_content(content_id: str) -> dict[str, Any] | None:
    for domain in ("movies", "series", "episodes"):
        item = STORE.read(domain, content_id)
        if item and item.get("published", True):
            return item
    return None


def analyze_source_job(job_id: str, source_id: str) -> dict[str, Any]:
    source = STORE.read("sources", source_id)
    if not source: raise RuntimeError("Source not found")
    STORE.patch("sources", source_id, {"status": "analyzing", "last_scan": now_iso()})
    extensions = {"." + x.lower().lstrip(".") for x in SETTINGS["video_extensions"]}
    files: list[tuple[str, int]] = []
    unwanted: list[str] = []
    if source.get("type", "local") == "local":
        root = Path(source.get("path", "")).expanduser().resolve()
        allowed = [Path(p).expanduser().resolve() for p in SETTINGS["allowed_source_roots"]]
        if not source.get("allow_external_path") and not any(root == p or p in root.parents for p in allowed):
            raise RuntimeError("المسار خارج الجذور المسموحة")
        if not root.is_dir(): raise RuntimeError("Source path not found")
        for path in root.rglob("*"):
            if not path.is_file(): continue
            if path.suffix.lower() in extensions:
                files.append((str(path), path.stat().st_size))
            elif path.suffix.lower().lstrip(".") not in set(SETTINGS["subtitle_extensions"]):
                unwanted.append(path.name)
    else:
        storage = STORE.read("storage", source.get("storage_id"))
        if not storage: raise RuntimeError("Storage not found")
        cfg = storage_cfg(storage); root = secure_remote_join(cfg["remote_path"], source.get("path", ""))
        if cfg["protocol"] == "SFTP":
            if paramiko is None: raise RuntimeError("SFTP support requires paramiko")
            transport = paramiko.Transport((cfg["host"], cfg["port"])); transport.connect(username=cfg["username"], password=cfg["password"])
            sftp = paramiko.SFTPClient.from_transport(transport)
            stack = [root]
            while stack:
                folder = stack.pop()
                for attr in sftp.listdir_attr(folder):
                    p = posixpath.join(folder, attr.filename)
                    if str(attr.longname).startswith("d"): stack.append(p)
                    elif Path(p).suffix.lower() in extensions: files.append((p, int(attr.st_size)))
                    elif Path(p).suffix.lower().lstrip(".") not in set(SETTINGS["subtitle_extensions"]): unwanted.append(attr.filename)
            sftp.close(); transport.close()
        else:
            ftp = ftplib.FTP(); ftp.connect(cfg["host"], cfg["port"], timeout=20); ftp.login(cfg["username"], cfg["password"])
            stack = [root]
            while stack:
                folder = stack.pop()
                for name, facts in ftp.mlsd(folder):
                    p = posixpath.join(folder, name)
                    if facts.get("type") == "dir": stack.append(p)
                    elif Path(p).suffix.lower() in extensions: files.append((p, int(facts.get("size", 0))))
                    elif Path(p).suffix.lower().lstrip(".") not in set(SETTINGS["subtitle_extensions"]): unwanted.append(name)
            ftp.quit()
    results = []
    existing_fingerprints = {x.get("fingerprint"): x for x in STORE.all("sources/files") if x.get("fingerprint")}
    tmdb_suggestions: dict[str, dict[str, Any] | None] = {}
    tmdb_key = SETTINGS.get("tmdb_api_key") or os.getenv("TMDB_API_KEY")
    total = max(1, len(files))
    for index, (path_text, size) in enumerate(files, 1):
        name = Path(path_text).name; season, episode = detect_episode(name, str(Path(path_text).parent))
        clean_title = re.sub(r"[._]+", " ", Path(name).stem)
        clean_title = re.sub(r"S\d+E\d+|\d+x\d+|(?:19|20)\d{2}.*$", "", clean_title, flags=re.I).strip(" -")
        if clean_title and clean_title not in tmdb_suggestions and tmdb_key and len(tmdb_suggestions) < 20:
            try:
                tmdb_response = requests.get(f"{config.TMDB_BASE_URL}/search/multi", params={"api_key": tmdb_key, "query": clean_title, "language": SETTINGS["tmdb_language"]}, timeout=6)
                candidate = (tmdb_response.json().get("results") or [None])[0] if tmdb_response.ok else None
                tmdb_suggestions[clean_title] = ({"tmdb_id": candidate.get("id"), "type": candidate.get("media_type"),
                    "title": candidate.get("title") or candidate.get("name"), "year": (candidate.get("release_date") or candidate.get("first_air_date") or "")[:4],
                    "rating": candidate.get("vote_average")} if candidate else None)
            except (requests.RequestException, ValueError, AttributeError):
                tmdb_suggestions[clean_title] = None
        fingerprint = hashlib.sha256(f"{size}:{name.lower()}".encode()).hexdigest()
        duplicate = existing_fingerprints.get(fingerprint)
        media_info = probe_media(Path(path_text)) if source.get("type", "local") == "local" else {}
        if source.get("type", "local") == "local":
            video_path = Path(path_text)
            sidecars = []
            for ext in SETTINGS["subtitle_extensions"]:
                for subtitle in video_path.parent.glob(f"{video_path.stem}*.{ext.lstrip('.')}"):
                    language_match = re.search(r"\.([A-Za-z]{2,3})\.(?:srt|vtt)$", subtitle.name, re.I)
                    sidecars.append({"language": language_match.group(1).lower() if language_match else "und", "format": subtitle.suffix.lower().lstrip("."), "path": str(subtitle.resolve())})
            media_info["external_subtitles"] = sidecars
        record = {
            "id": new_id("file"), "source_id": source_id, "storage_id": source.get("storage_id"),
            "local_path": path_text if source.get("type", "local") == "local" else None,
            "remote_path": posixpath.relpath(path_text, str(root)) if source.get("type") == "remote" else None,
            "display_name": name, "size": size, "fingerprint": fingerprint,
            "detected": {"title": clean_title, "season": season, "episode": episode, "year": (MOVIE_YEAR.search(name).group(0) if MOVIE_YEAR.search(name) else None)},
            "tmdb_suggestion": tmdb_suggestions.get(clean_title),
            "duplicate_of": duplicate.get("id") if duplicate else None, "mapping_status": "review",
            "content_id": None, "published": False, "primary": not bool(duplicate), "priority": 100,
            "media": media_info,
            "created_at": now_iso(),
        }
        STORE.write("sources/files", record["id"], record); results.append(record["id"])
        existing_fingerprints[fingerprint] = record
        if index % 5 == 0: JOBS.progress(job_id, round(index / total * 90), f"تحليل {index} من {total}")
    STORE.patch("sources", source_id, {"status": "review", "file_count": len(results), "unwanted_count": len(unwanted),
                                              "unwanted_files": unwanted[:100], "last_scan": now_iso()})
    log_event("source", "info", "Source analysis completed", source_id=source_id, files=len(results), unwanted=len(unwanted))
    return {"files": len(results), "unwanted": len(unwanted), "file_ids": results[:100]}


def library_scan_job(job_id: str) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    mappings = STORE.all("sources/files")
    total = max(1, len(mappings))
    seen: dict[str, str] = {}
    for idx, item in enumerate(mappings, 1):
        if item.get("content_id") and not get_content(item["content_id"]):
            issues.append({"type": "broken_mapping", "id": item["id"], "message": "الربط يشير إلى محتوى غير موجود"})
        if item.get("local_path") and not Path(item["local_path"]).is_file():
            issues.append({"type": "missing_file", "id": item["id"], "message": "الملف المحلي مفقود"})
        fp = item.get("fingerprint")
        if fp and fp in seen: issues.append({"type": "duplicate", "id": item["id"], "other": seen[fp], "message": "ملف مكرر"})
        elif fp: seen[fp] = item["id"]
        if idx % 20 == 0: JOBS.progress(job_id, round(idx / total * 80), "فحص الربط والملفات")
    source_ids = {x.get("id") for x in STORE.all("sources")}
    for mapping in mappings:
        if mapping.get("source_id") not in source_ids:
            issues.append({"type": "orphan_json", "id": mapping["id"], "message": "سجل ملف بلا Source موجود"})
    for item in STORE.all("movies") + STORE.all("series"):
        if not item.get("title") or not item.get("poster") or not item.get("description"):
            issues.append({"type": "missing_metadata", "id": item.get("id"), "message": "بيانات أساسية ناقصة"})
    series_ids = {x.get("id") for x in STORE.all("series")}
    for episode in STORE.all("episodes"):
        valid_number = isinstance(episode.get("season_number"), int) and isinstance(episode.get("episode_number"), int) and episode.get("episode_number", 0) > 0
        if episode.get("series_id") not in series_ids or not valid_number:
            issues.append({"type": "invalid_episode", "id": episode.get("id"), "message": "حلقة بلا مسلسل صالح أو ترقيم صحيح"})
    for storage in STORE.all("storage"):
        if storage.get("enabled") and storage.get("status") in {"offline", "error"}:
            issues.append({"type": "offline_storage", "id": storage["id"], "message": "مساحة تخزين غير متصلة"})
    report = {"id": new_id("scan"), "created_at": now_iso(), "issues": issues, "summary": dict(defaultdict(int))}
    for issue in issues: report["summary"][issue["type"]] = report["summary"].get(issue["type"], 0) + 1
    STORE.write("library", "last_scan", report)
    return {"issue_count": len(issues), "summary": report["summary"]}


JOBS.register("source_analysis", analyze_source_job)
JOBS.register("library_scan", library_scan_job)
JOBS.register("cache_cleanup", lambda job_id, kind: CACHE.evict(kind, force=True))


# --------------------------------------------------------------------------------------
# Flask application and UI pages
# --------------------------------------------------------------------------------------
app = Flask(__name__)
app.config.update(SECRET_KEY=APP_SECRET, MAX_CONTENT_LENGTH=4 * 1024 * 1024, JSON_AS_ASCII=False)
if config.TRUST_PROXY:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


@app.before_request
def load_request_identity():
    g.user = None; g.session = None
    token = request.cookies.get("stream_session") or (request.headers.get("Authorization", "").removeprefix("Bearer ").strip())
    if not token: return
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    session = STORE.read("sessions", token_hash)
    if not session or session.get("revoked") or parse_iso(session.get("expires_at")) < dt.datetime.now(UTC):
        return
    user = STORE.read("users", session.get("user_id"))
    if user and user.get("enabled", True):
        g.user, g.session = user, session
        if time.time() - parse_iso(session.get("last_seen")).timestamp() > 60:
            STORE.patch("sessions", token_hash, {"last_seen": now_iso()})


@app.after_request
def secure_headers(response: Response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self' https://image.tmdb.org data:; style-src 'self' 'unsafe-inline'; script-src 'self' https://cdn.jsdelivr.net; media-src 'self' blob:; connect-src 'self'; font-src 'self' data:")
    if request.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.errorhandler(404)
def not_found(_):
    if request.path.startswith("/api/"): return json_error("العنصر المطلوب غير موجود.", 404, "not_found")
    return render_template("public/index.html", page="not-found", settings=SETTINGS), 404


@app.errorhandler(500)
def server_error(error):
    log_event("system", "error", "Unhandled web error", path=request.path, error=str(error))
    if request.path.startswith("/api/"): return json_error("حدث خطأ داخلي. حاول لاحقاً.", 500, "internal_error")
    return render_template("public/index.html", page="error", settings=SETTINGS), 500


@app.get("/")
@app.get("/movies")
@app.get("/series")
@app.get("/search")
@app.get("/favorites")
@app.get("/history")
def public_page():
    return render_template("public/index.html", page=request.path.strip("/") or "home", settings=SETTINGS)


@app.get("/movie/<content_id>")
@app.get("/series/<content_id>")
def detail_page(content_id: str):
    if not ID_RE.fullmatch(content_id): abort(404)
    return render_template("public/index.html", page="detail", content_id=content_id, settings=SETTINGS)


@app.get("/watch/<content_id>")
def watch_page(content_id: str):
    if not ID_RE.fullmatch(content_id) or not get_content(content_id): abort(404)
    return render_template("public/watch.html", content_id=content_id, settings=SETTINGS)


@app.get("/admin")
@app.get("/admin/<path:section>")
def admin_page(section: str = "dashboard"):
    return render_template("admin/index.html", section=section.split("/")[0], settings=SETTINGS)


# --------------------------------------------------------------------------------------
# Public API, users and sessions
# --------------------------------------------------------------------------------------
@app.get("/api/home")
@rate_limit("api", "api_rate_limit")
def api_home():
    items = all_content()
    movies = [safe_content(x) for x in items if x.get("type") == "movie"]
    series = [safe_content(x) for x in items if x.get("type") == "series"]
    episodes = sorted([safe_content(x) for x in STORE.all("episodes") if x.get("published", True)], key=lambda x: x.get("created_at", ""), reverse=True)
    progress = []
    favorites: set[str] = set()
    if g.user:
        progress = sorted(g.user.get("progress", {}).values(), key=lambda x: x.get("last_watched", ""), reverse=True)
        favorites = set(g.user.get("favorites", []))
    featured = next((safe_content(x) for x in items if x.get("featured")), safe_content(items[0]) if items else None)
    return jsonify({"ok": True, "data": {"featured": featured, "trending": [safe_content(x) for x in items if x.get("trending")][:12],
        "popular": [safe_content(x) for x in items if x.get("popular")][:12], "recent": [safe_content(x) for x in sorted(items, key=lambda y: y.get("created_at", ""), reverse=True)][:12],
        "movies": movies[:16], "series": series[:16], "episodes": episodes[:16],
        "recommended": [safe_content(x) for x in items if x.get("recommended")][:12],
        "genres": sorted({genre for x in items for genre in x.get("genres", [])}),
        "continue_watching": progress[:12], "favorites": list(favorites), "user": public_user(g.user) if g.user else None}})


@app.get("/api/search")
@rate_limit("api", "api_rate_limit")
def api_search():
    query = request.args.get("q", "").strip().casefold()[:100]
    kind = request.args.get("type", "all")
    genre = request.args.get("genre", "").strip().casefold()
    if len(query) < 2 and not genre: return jsonify({"ok": True, "data": []})
    results = []
    for item in all_content():
        haystack = " ".join([item.get("title", ""), item.get("original_title", ""), " ".join(item.get("genres", []))]).casefold()
        if query and query not in haystack: continue
        if kind in {"movie", "series"} and item.get("type") != kind: continue
        if genre and genre not in [x.casefold() for x in item.get("genres", [])]: continue
        results.append(safe_content(item))
    return jsonify({"ok": True, "data": results[:60]})


@app.get("/api/content")
def api_content_query():
    content_id = request.args.get("id", "")
    if not ID_RE.fullmatch(content_id): return json_error("معرّف غير صالح.")
    return api_content(content_id)


@app.get("/api/content/<content_id>")
def api_content(content_id: str):
    item = get_content(content_id)
    if not item: return json_error("المحتوى غير موجود.", 404, "not_found")
    result = safe_content(item, include_episodes=item.get("type") == "series")
    similar = [safe_content(x) for x in all_content() if x["id"] != content_id and set(x.get("genres", [])) & set(item.get("genres", []))][:12]
    result["similar"] = similar
    if g.user:
        result["favorite"] = content_id in g.user.get("favorites", [])
        result["progress"] = g.user.get("progress", {}).get(content_id)
    return jsonify({"ok": True, "data": result})


@app.post("/api/user/login")
@rate_limit("login", "login_rate_limit")
def login():
    body = request.get_json(silent=True) or {}
    username = str(body.get("username", "")).strip().casefold()[:80]
    password = str(body.get("password", ""))
    user = next((u for u in STORE.all("users") if u.get("username", "").casefold() == username), None)
    if not user or not user.get("enabled", True) or not check_password_hash(user.get("password_hash", ""), password):
        log_event("security", "warning", "Failed login", username=username, ip=client_ip())
        time.sleep(0.15)
        return json_error("بيانات الدخول غير صحيحة.", 401, "invalid_credentials")
    raw_token = secrets.token_urlsafe(40); token_hash = hashlib.sha256(raw_token.encode()).hexdigest(); csrf = secrets.token_urlsafe(24)
    expires = dt.datetime.now(UTC) + dt.timedelta(hours=int(SETTINGS["session_hours"]))
    session = {"id": token_hash, "user_id": user["id"], "csrf": csrf, "created_at": now_iso(), "last_seen": now_iso(),
               "expires_at": expires.isoformat(), "ip": client_ip(), "user_agent": request.user_agent.string[:240], "revoked": False}
    STORE.write("sessions", token_hash, session)
    response = make_response(jsonify({"ok": True, "data": {"user": public_user(user), "csrf": csrf}}))
    response.set_cookie("stream_session", raw_token, httponly=True, secure=config.COOKIE_SECURE, samesite="Lax", max_age=int(SETTINGS["session_hours"]) * 3600, path="/")
    response.set_cookie("stream_csrf", csrf, httponly=False, secure=config.COOKIE_SECURE, samesite="Lax", max_age=int(SETTINGS["session_hours"]) * 3600, path="/")
    log_event("users", "info", "User login", user_id=user["id"])
    return response


@app.post("/api/user/logout")
@require_auth()
def logout():
    STORE.patch("sessions", g.session["id"], {"revoked": True, "revoked_at": now_iso()})
    response = make_response(jsonify({"ok": True}))
    response.delete_cookie("stream_session", path="/"); response.delete_cookie("stream_csrf", path="/")
    return response


@app.get("/api/user/me")
def user_me():
    if not g.user: return jsonify({"ok": True, "data": None})
    return jsonify({"ok": True, "data": {**public_user(g.user), "favorites": g.user.get("favorites", []), "progress": g.user.get("progress", {}), "csrf": g.session.get("csrf")}})


@app.post("/api/user/favorites/<content_id>")
@require_auth("profile.write")
def toggle_favorite(content_id: str):
    if not get_content(content_id): return json_error("المحتوى غير موجود.", 404)
    favorites = list(g.user.get("favorites", []))
    if content_id in favorites: favorites.remove(content_id); active = False
    else: favorites.append(content_id); active = True
    STORE.patch("users", g.user["id"], {"favorites": favorites})
    return jsonify({"ok": True, "data": {"active": active}})


@app.get("/api/user/history")
@require_auth("watch")
def user_history():
    progress = sorted(g.user.get("progress", {}).values(), key=lambda x: x.get("last_watched", ""), reverse=True)
    return jsonify({"ok": True, "data": progress})


@app.get("/api/session")
@require_auth()
def user_sessions():
    sessions = [x for x in STORE.all("sessions") if x.get("user_id") == g.user["id"] and not x.get("revoked")]
    for item in sessions: item.pop("csrf", None)
    return jsonify({"ok": True, "data": sessions})


@app.delete("/api/session/<session_id>")
@require_auth()
def revoke_session(session_id: str):
    item = STORE.read("sessions", session_id)
    if not item or (item.get("user_id") != g.user["id"] and not has_permission(g.user, "*")): return json_error("الجلسة غير موجودة.", 404)
    STORE.patch("sessions", session_id, {"revoked": True, "revoked_at": now_iso()})
    return jsonify({"ok": True})


# --------------------------------------------------------------------------------------
# Secure player API and byte-range streaming
# --------------------------------------------------------------------------------------
def active_playbacks(user_id: str) -> list[dict[str, Any]]:
    current = dt.datetime.now(UTC)
    return [x for x in STORE.all("sessions") if x.get("kind") == "playback" and x.get("user_id") == user_id and not x.get("revoked") and parse_iso(x.get("expires_at")) > current]


def playback_payload(token: str) -> tuple[dict[str, Any] | None, Any | None]:
    try:
        payload = SIGNER.loads(token, max_age=int(SETTINGS["playback_token_minutes"]) * 60)
    except (BadSignature, SignatureExpired):
        return None, json_error("انتهت جلسة التشغيل.", 401, "playback_expired")
    session = STORE.read("sessions", payload.get("sid", ""))
    if not session or session.get("revoked") or session.get("nonce") != payload.get("nonce"):
        return None, json_error("جلسة التشغيل غير صالحة.", 401, "playback_revoked")
    if SETTINGS.get("bind_playback_ip") and session.get("ip") != client_ip():
        return None, json_error("جلسة التشغيل غير صالحة.", 401, "ip_mismatch")
    return session, None


@app.post("/api/player/start")
@require_auth("watch")
@rate_limit("playback", "playback_rate_limit")
def player_start():
    body = request.get_json(silent=True) or {}; content_id = str(body.get("content_id", ""))
    content = get_content(content_id)
    if not content: return json_error("المحتوى غير متاح.", 404, "content_unavailable")
    active = active_playbacks(g.user["id"]); maximum = int(g.user.get("max_active_streams", SETTINGS["max_active_streams"]))
    if len(active) >= maximum:
        if SETTINGS.get("stream_conflict_policy") == "terminate_old":
            for old in active[:len(active) - maximum + 1]: STORE.patch("sessions", old["id"], {"revoked": True, "ended_at": now_iso()})
        else: return json_error("تم بلوغ الحد الأقصى للأجهزة.", 409, "stream_limit")
    mapping, path, storage_id = resolve_mapping(content_id)
    if not mapping:
        return json_error("هذا المحتوى غير متاح للمشاهدة حالياً.", 409, "no_playable_source")
    if path is None:
        return json_error("يتم تجهيز المحتوى من التخزين الآمن. أعد المحاولة بعد قليل.", 202, "preparing_remote")
    media = mapping.get("media") or probe_media(path)
    if not mapping.get("media"): STORE.patch("sources/files", mapping["id"], {"media": media})
    pipeline = choose_pipeline(media, body.get("capabilities") or {})
    sid = new_id("play"); nonce = secrets.token_urlsafe(18)
    expires = dt.datetime.now(UTC) + dt.timedelta(minutes=int(SETTINGS["playback_token_minutes"]))
    transcode_key = None
    if pipeline != "direct_play":
        profile = "h264-aac-hls" if pipeline == "video_transcode" else f"{pipeline}-hls"
        transcode_key = hashlib.sha256(f"{mapping['fingerprint']}:{profile}".encode()).hexdigest()[:32]
    session = {"id": sid, "kind": "playback", "user_id": g.user["id"], "content_id": content_id,
               "mapping_id": mapping["id"], "pipeline": pipeline, "transcode_key": transcode_key, "nonce": nonce, "ip": client_ip(),
               "created_at": now_iso(), "last_seen": now_iso(), "expires_at": expires.isoformat(), "revoked": False}
    STORE.write("sessions", sid, session)
    token = SIGNER.dumps({"sid": sid, "nonce": nonce})
    preparing = False
    if transcode_key:
        playlist = config.CACHE_DIR / "compatibility" / transcode_key / "index.m3u8"
        if not playlist.exists():
            existing = next((j for j in STORE.all("jobs") if j.get("kind") == "transcode" and j.get("payload", {}).get("cache_key") == transcode_key and j.get("status") in {"queued", "running"}), None)
            if not existing:
                existing = JOBS.enqueue("transcode", {"mapping_id": mapping["id"], "cache_key": transcode_key, "pipeline": pipeline, "seek": float(body.get("seek", 0) or 0)})
            session["transcode_job_id"] = existing["id"]
            STORE.write("sessions", sid, session)
            preparing = True
        stream_endpoint = url_for("player_hls", token=token, segment="index.m3u8")
    else:
        stream_endpoint = url_for("player_stream", token=token)
    log_event("streaming", "info", "Playback started", user_id=g.user["id"], content_id=content_id, pipeline=pipeline, storage_id=storage_id)
    skip = STORE.read("skip_intro", content_id, {}) or {k: content.get(k) for k in ("intro_start", "intro_end", "recap_start", "recap_end") if content.get(k) is not None}
    return jsonify({"ok": True, "data": {"session_token": token, "session_id": sid, "stream_endpoint": stream_endpoint,
                    "expiration": expires.isoformat(), "pipeline": pipeline, "preparing": preparing,
                    "status_endpoint": url_for("player_status", token=token),
                    "media": {"duration": media.get("duration"), "audio_tracks": media.get("audio_tracks", []),
                              "subtitle_tracks": media.get("subtitle_tracks", []),
                              "external_subtitles": [{"language": sub.get("language", "und"), "format": sub.get("format", "vtt"),
                                  "url": url_for("player_subtitle", token=token, index=i)} for i, sub in enumerate(media.get("external_subtitles", []))]}, "skip": skip}})


@app.get("/api/player/stream/<token>")
@rate_limit("stream", "playback_rate_limit")
def player_stream(token: str):
    session, error = playback_payload(token)
    if error: return error
    mapping = STORE.read("sources/files", session["mapping_id"])
    if not mapping: return json_error("المصدر غير متاح.", 404)
    _, path, _ = resolve_mapping(session["content_id"])
    if not path or not path.is_file(): return json_error("المصدر غير متاح حالياً.", 503, "source_unavailable")
    size = path.stat().st_size; range_header = request.headers.get("Range")
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if not range_header:
        response = send_file(path, mimetype=mime, conditional=True)
        response.headers["Accept-Ranges"] = "bytes"; return response
    match = re.match(r"bytes=(\d*)-(\d*)", range_header)
    if not match: return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    start = int(match.group(1) or 0); end = int(match.group(2) or min(size - 1, start + 8 * 1024 * 1024 - 1))
    end = min(end, size - 1)
    if start >= size or end < start: return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    length = end - start + 1
    def generate():
        with path.open("rb") as handle:
            handle.seek(start); remaining = length
            while remaining:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk: break
                remaining -= len(chunk); yield chunk
    STORE.patch("sessions", session["id"], {"last_seen": now_iso()})
    return Response(generate(), 206, mimetype=mime, headers={"Content-Range": f"bytes {start}-{end}/{size}", "Accept-Ranges": "bytes", "Content-Length": str(length), "Cache-Control": "private, no-store"})


@app.get("/api/player/status/<token>")
def player_status(token: str):
    session, error = playback_payload(token)
    if error: return error
    if session.get("pipeline") == "direct_play":
        return jsonify({"ok": True, "data": {"ready": True, "progress": 100, "message": "جاهز"}})
    playlist = config.CACHE_DIR / "compatibility" / str(session.get("transcode_key")) / "index.m3u8"
    job = STORE.read("jobs", session.get("transcode_job_id", ""), {}) or {}
    ready = playlist.exists() and any((playlist.parent).glob("segment-*.ts"))
    return jsonify({"ok": True, "data": {"ready": ready, "progress": job.get("progress", 100 if ready else 0),
                    "status": job.get("status", "completed" if ready else "waiting"), "message": job.get("message", "يتم تجهيز المحتوى")}})


@app.get("/api/player/hls/<token>/<path:segment>")
def player_hls(token: str, segment: str):
    session, error = playback_payload(token)
    if error: return error
    if not session.get("transcode_key") or Path(segment).name != segment or not re.fullmatch(r"(?:index\.m3u8|segment-\d{6}\.ts)", segment):
        return json_error("طلب تشغيل غير صالح.", 400)
    root = config.CACHE_DIR / "compatibility" / session["transcode_key"]
    path = root / segment
    if not path.is_file():
        return json_error("يتم تجهيز الجزء المطلوب.", 425, "segment_preparing")
    if segment.endswith(".m3u8"):
        text = path.read_text("utf-8")
        text = re.sub(r"^(segment-\d{6}\.ts)$", lambda m: url_for("player_hls", token=token, segment=m.group(1)), text, flags=re.M)
        return Response(text, mimetype="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
    return send_file(path, mimetype="video/mp2t", conditional=True, max_age=60)


@app.get("/api/player/subtitle/<token>/<int:index>")
def player_subtitle(token: str, index: int):
    session, error = playback_payload(token)
    if error: return error
    mapping = STORE.read("sources/files", session.get("mapping_id", ""), {}) or {}
    subtitles = mapping.get("media", {}).get("external_subtitles", [])
    if index < 0 or index >= len(subtitles): return json_error("الترجمة غير موجودة.", 404)
    path = Path(subtitles[index].get("path", ""))
    if not path.is_file(): return json_error("الترجمة غير متاحة.", 404)
    text = path.read_text("utf-8-sig", errors="replace")
    if path.suffix.lower() == ".srt":
        text = "WEBVTT\n\n" + re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
    return Response(text, mimetype="text/vtt", headers={"Cache-Control": "private, max-age=300"})


@app.post("/api/player/progress")
@require_auth("watch")
def player_progress():
    body = request.get_json(silent=True) or {}; content_id = str(body.get("content_id", "")); content = get_content(content_id)
    if not content: return json_error("المحتوى غير موجود.", 404)
    position = max(0, float(body.get("position", 0))); duration = max(position, float(body.get("duration", 0)))
    parent = get_content(content.get("series_id")) if content.get("type") == "episode" else content
    entry = {"content_id": content_id, "series_id": content.get("series_id"), "title": content.get("title"),
             "parent_title": parent.get("title") if parent else None, "poster": (parent or content).get("poster"),
             "position": round(position, 1), "duration": round(duration, 1), "percent": round(position * 100 / max(duration, 1), 1),
             "season_number": content.get("season_number"), "episode_number": content.get("episode_number"), "last_watched": now_iso()}
    progress = dict(g.user.get("progress", {})); progress[content_id] = entry
    if duration and position / duration >= .95: entry["completed"] = True
    STORE.patch("users", g.user["id"], {"progress": progress})
    sid = body.get("session_id")
    if sid and STORE.read("sessions", sid, {}).get("user_id") == g.user["id"]: STORE.patch("sessions", sid, {"last_seen": now_iso(), "position": position})
    return jsonify({"ok": True, "data": entry})


@app.post("/api/player/stop")
@require_auth("watch")
def player_stop():
    sid = str((request.get_json(silent=True) or {}).get("session_id", "")); session = STORE.read("sessions", sid)
    if session and session.get("user_id") == g.user["id"]: STORE.patch("sessions", sid, {"revoked": True, "ended_at": now_iso()})
    return jsonify({"ok": True})


# --------------------------------------------------------------------------------------
# Admin API
# --------------------------------------------------------------------------------------
@app.get("/api/admin/dashboard")
@require_auth("monitor.read")
def admin_dashboard():
    cpu = psutil.cpu_percent(interval=0.05); mem = psutil.virtual_memory(); disk = psutil.disk_usage(config.BASE_DIR)
    net = psutil.net_io_counters(); storages = [storage_public(x) for x in ordered_storages(include_disabled=True)]
    data = {"counts": {"movies": len(STORE.all("movies")), "series": len(STORE.all("series")), "episodes": len(STORE.all("episodes")),
            "users": len(STORE.all("users")), "active_streams": len([x for x in STORE.all("sessions") if x.get("kind") == "playback" and not x.get("revoked") and parse_iso(x.get("expires_at")) > dt.datetime.now(UTC)]),
            "transcoding": len([x for x in STORE.all("jobs") if x.get("kind") == "transcode" and x.get("status") == "running"])},
            "system": {"cpu": cpu, "ram_percent": mem.percent, "ram_used": mem.used, "ram_total": mem.total,
            "disk_percent": disk.percent, "disk_used": disk.used, "disk_total": disk.total, "network_sent": net.bytes_sent, "network_received": net.bytes_recv},
            "cache": CACHE.stats(), "storages": storages, "jobs": sorted(STORE.all("jobs"), key=lambda x: x.get("created_at", ""), reverse=True)[:8], "logs": recent_logs(8)}
    return jsonify({"ok": True, "data": data})


@app.get("/api/admin/library")
@require_auth("library.read")
def admin_library():
    return jsonify({"ok": True, "data": {"movies": STORE.all("movies"), "series": STORE.all("series"), "episodes": STORE.all("episodes"), "last_scan": STORE.read("library", "last_scan")}})


@app.post("/api/admin/library/scan")
@require_auth("library.write")
def admin_library_scan():
    return jsonify({"ok": True, "data": JOBS.enqueue("library_scan", {})}), 202


@app.post("/api/admin/content")
@require_auth("library.write")
def admin_content_create():
    body = request.get_json(silent=True) or {}; kind = body.get("type")
    if kind not in {"movie", "series", "episode"}: return json_error("نوع المحتوى غير صالح.")
    title = str(body.get("title", "")).strip()[:180]
    if not title: return json_error("العنوان مطلوب.")
    domain = {"movie": "movies", "series": "series", "episode": "episodes"}[kind]
    item = {k: v for k, v in body.items() if k not in {"id", "file", "path", "source_url"}}
    item.update(id=new_id({"movie": "mov", "series": "ser", "episode": "ep"}[kind]), type=kind, title=title,
                genres=[str(x)[:40] for x in body.get("genres", [])][:10], published=bool(body.get("published", False)), created_at=now_iso(), updated_at=now_iso())
    if kind == "episode" and not STORE.read("series", str(body.get("series_id", ""))): return json_error("المسلسل غير موجود.")
    STORE.write(domain, item["id"], item); log_event("source", "info", "Content created", content_id=item["id"], user_id=g.user["id"])
    return jsonify({"ok": True, "data": item}), 201


@app.patch("/api/admin/content/<content_id>")
@require_auth("library.write")
def admin_content_update(content_id: str):
    item = get_content(content_id)
    if not item: return json_error("المحتوى غير موجود.", 404)
    body = request.get_json(silent=True) or {}; blocked = {"id", "type", "local_path", "remote_path", "password"}
    changes = {k: v for k, v in body.items() if k not in blocked}; changes["updated_at"] = now_iso()
    domain = {"movie": "movies", "series": "series", "episode": "episodes"}[item["type"]]
    return jsonify({"ok": True, "data": STORE.patch(domain, content_id, changes)})


@app.get("/api/admin/sources")
@require_auth("sources.manage")
def admin_sources():
    source_id = request.args.get("id")
    data = STORE.all("sources")
    files = STORE.all("sources/files") if source_id else []
    if source_id: files = [x for x in files if x.get("source_id") == source_id]
    return jsonify({"ok": True, "data": {"sources": data, "files": files}})


@app.post("/api/admin/sources")
@require_auth("sources.manage")
def admin_source_create():
    body = request.get_json(silent=True) or {}; source_type = str(body.get("type", "local"))
    if source_type not in {"local", "remote"}: return json_error("نوع المصدر غير صالح.")
    if source_type == "remote" and not STORE.read("storage", str(body.get("storage_id", ""))): return json_error("التخزين غير موجود.")
    item = {"id": new_id("src"), "name": str(body.get("name", "مصدر جديد"))[:100], "type": source_type,
            "path": str(body.get("path", "")), "storage_id": body.get("storage_id"), "enabled": bool(body.get("enabled", True)),
            "allow_external_path": bool(body.get("allow_external_path", False)), "status": "new", "file_count": 0, "created_at": now_iso()}
    STORE.write("sources", item["id"], item)
    return jsonify({"ok": True, "data": item}), 201


@app.post("/api/admin/sources/<source_id>/analyze")
@require_auth("sources.manage")
def admin_source_analyze(source_id: str):
    if not STORE.read("sources", source_id): return json_error("المصدر غير موجود.", 404)
    return jsonify({"ok": True, "data": JOBS.enqueue("source_analysis", {"source_id": source_id})}), 202


@app.post("/api/admin/mappings/<file_id>")
@require_auth("sources.manage")
def admin_mapping(file_id: str):
    file = STORE.read("sources/files", file_id)
    if not file: return json_error("الملف غير موجود.", 404)
    body = request.get_json(silent=True) or {}; content_id = str(body.get("content_id", ""))
    if not get_content(content_id): return json_error("المحتوى غير موجود.")
    target = get_content(content_id) or {}
    identity = {"movie_id": None, "series_id": None, "season_id": None, "episode_id": None}
    if target.get("type") == "movie": identity["movie_id"] = content_id
    elif target.get("type") == "episode":
        identity.update(series_id=target.get("series_id"), season_id=f"{target.get('series_id')}-s{int(target.get('season_number', 0)):02}", episode_id=content_id)
    elif target.get("type") == "series": identity["series_id"] = content_id
    changes = {"content_id": content_id, **identity, "mapping_status": "published" if body.get("publish", True) else "mapped",
               "published": bool(body.get("publish", True)), "primary": bool(body.get("primary", True)), "priority": int(body.get("priority", 100)), "mapped_at": now_iso(), "mapped_by": g.user["id"]}
    mapped = STORE.patch("sources/files", file_id, changes)
    if mapped.get("published") and mapped.get("local_path") and int(SETTINGS.get("instant_start_minutes", 0)) > 0:
        JOBS.enqueue("instant_start", {"mapping_id": file_id}, "low")
    return jsonify({"ok": True, "data": mapped})


@app.get("/api/admin/storage")
@require_auth("storage.manage")
def admin_storage_list():
    return jsonify({"ok": True, "data": [storage_public(x) for x in ordered_storages(include_disabled=True)]})


@app.post("/api/admin/storage/test")
@require_auth("storage.manage")
def admin_storage_test():
    body = request.get_json(silent=True) or {}
    existing = STORE.read("storage", str(body.get("id", "")), {}) or {}
    if not body.get("password") and existing.get("password_enc"): body["password"] = decrypt_secret(existing["password_enc"])
    try: clean = validate_storage(body)
    except (ValueError, TypeError) as exc: return json_error(str(exc))
    result = _storage_connection_test(clean, bool(body.get("check_write", True)))
    fingerprint = hashlib.sha256(json.dumps({k: clean[k] for k in clean if k != "password"}, sort_keys=True).encode()).hexdigest()
    result["test_token"] = SIGNER.dumps({"kind": "storage_test", "fingerprint": fingerprint, "ok": result["connected"],
                                          "total": result.get("total"), "used": result.get("used"), "free": result.get("free"),
                                          "latency_ms": result.get("latency_ms")})
    log_event("storage", "info" if result["connected"] else "error", "Storage connection test", host=clean["host"], protocol=clean["protocol"], status=result["status"])
    if not result["connected"]:
        return jsonify({"ok": False, "error": {"code": "storage_test_failed", **result}}), 422
    return jsonify({"ok": True, "data": result})


@app.post("/api/admin/storage")
@require_auth("storage.manage")
def admin_storage_save():
    body = request.get_json(silent=True) or {}; existing = STORE.read("storage", str(body.get("id", "")), {}) or {}
    if not body.get("password") and existing.get("password_enc"): body["password"] = decrypt_secret(existing["password_enc"])
    try: clean = validate_storage(body)
    except (ValueError, TypeError) as exc: return json_error(str(exc))
    tested = False
    proof: dict[str, Any] = {}
    if body.get("test_token"):
        try:
            proof = SIGNER.loads(body["test_token"], max_age=600)
            fingerprint = hashlib.sha256(json.dumps({k: clean[k] for k in clean if k != "password"}, sort_keys=True).encode()).hexdigest()
            tested = proof.get("kind") == "storage_test" and proof.get("fingerprint") == fingerprint and proof.get("ok")
        except (BadSignature, SignatureExpired): pass
    if clean["protocol"] != "LOCAL" and not tested and not body.get("force_save"):
        return json_error("اختبر الاتصال بنجاح أولاً، أو اختر الحفظ رغم الخطأ.", 409, "storage_not_tested")
    item = {**existing, **{k: v for k, v in clean.items() if k != "password"}, "id": existing.get("id", new_id("stg")),
            "password_enc": encrypt_secret(clean["password"]), "status": "online" if tested else "error", "last_check": now_iso() if tested else existing.get("last_check"),
            "total": proof.get("total", existing.get("total")), "used": proof.get("used", existing.get("used")),
            "free": proof.get("free", existing.get("free")), "latency_ms": proof.get("latency_ms", existing.get("latency_ms")),
            "updated_at": now_iso(), "created_at": existing.get("created_at", now_iso())}
    STORE.write("storage", item["id"], item)
    return jsonify({"ok": True, "data": storage_public(item)}), (200 if existing else 201)


@app.delete("/api/admin/storage/<storage_id>")
@require_auth("storage.manage")
def admin_storage_delete(storage_id: str):
    if any(x.get("storage_id") == storage_id for x in STORE.all("sources/files")):
        return json_error("لا يمكن الحذف لوجود ملفات مرتبطة. عطّل التخزين بدلاً من ذلك.", 409)
    return jsonify({"ok": STORE.delete("storage", storage_id)})


@app.get("/api/admin/cache")
@require_auth("cache.manage")
def admin_cache():
    return jsonify({"ok": True, "data": {"stats": CACHE.stats(), "entries": sorted(STORE.all("cache"), key=lambda x: x.get("last_used", ""), reverse=True)[:200]}})


@app.post("/api/admin/cache/cleanup")
@require_auth("cache.manage")
def admin_cache_cleanup():
    kind = str((request.get_json(silent=True) or {}).get("kind", "temporary"))
    if kind not in CACHE.kinds: return json_error("نوع الكاش غير صالح.")
    return jsonify({"ok": True, "data": JOBS.enqueue("cache_cleanup", {"kind": kind}, "low")}), 202


@app.patch("/api/admin/cache/<cache_id>")
@require_auth("cache.manage")
def admin_cache_patch(cache_id: str):
    item = STORE.read("cache", cache_id)
    if not item: return json_error("العنصر غير موجود.", 404)
    body = request.get_json(silent=True) or {}; changes = {}
    if "pinned" in body: changes["pinned"] = bool(body["pinned"])
    if "priority" in body: changes["priority"] = max(1, min(100, int(body["priority"])))
    return jsonify({"ok": True, "data": STORE.patch("cache", cache_id, changes)})


@app.get("/api/admin/jobs")
@require_auth("jobs.read")
def admin_jobs():
    jobs = sorted(STORE.all("jobs"), key=lambda x: x.get("created_at", ""), reverse=True)
    return jsonify({"ok": True, "data": jobs[:250]})


@app.get("/api/admin/users")
@require_auth("*")
def admin_users():
    users = []
    for user in STORE.all("users"):
        clean = public_user(user); clean.update(enabled=user.get("enabled", True), max_active_streams=user.get("max_active_streams", SETTINGS["max_active_streams"]), favorites_count=len(user.get("favorites", [])))
        users.append(clean)
    return jsonify({"ok": True, "data": users})


@app.post("/api/admin/users")
@require_auth("*")
def admin_user_create():
    body = request.get_json(silent=True) or {}; username = str(body.get("username", "")).strip().casefold()
    if not re.fullmatch(r"[\w.@+-]{3,80}", username, re.UNICODE): return json_error("اسم المستخدم غير صالح.")
    if any(x.get("username", "").casefold() == username for x in STORE.all("users")): return json_error("اسم المستخدم مستخدم.", 409)
    password = str(body.get("password", ""))
    if len(password) < 10: return json_error("كلمة المرور يجب ألا تقل عن 10 أحرف.")
    role = body.get("role", "viewer")
    if role not in ROLE_PERMISSIONS: return json_error("الدور غير صالح.")
    item = {"id": new_id("usr"), "username": username, "display_name": str(body.get("display_name", username))[:80],
            "password_hash": generate_password_hash(password, method="scrypt"), "role": role, "enabled": True,
            "favorites": [], "progress": {}, "created_at": now_iso(), "max_active_streams": int(body.get("max_active_streams", SETTINGS["max_active_streams"]))}
    STORE.write("users", item["id"], item); return jsonify({"ok": True, "data": public_user(item)}), 201


@app.patch("/api/admin/users/<user_id>")
@require_auth("*")
def admin_user_update(user_id: str):
    user = STORE.read("users", user_id)
    if not user: return json_error("المستخدم غير موجود.", 404)
    body = request.get_json(silent=True) or {}; changes = {}
    for key in ("display_name", "enabled", "max_active_streams", "role"):
        if key in body: changes[key] = body[key]
    if changes.get("role") not in ROLE_PERMISSIONS and "role" in changes: return json_error("الدور غير صالح.")
    if body.get("password"):
        if len(str(body["password"])) < 10: return json_error("كلمة المرور قصيرة.")
        changes["password_hash"] = generate_password_hash(str(body["password"]), method="scrypt")
    return jsonify({"ok": True, "data": public_user(STORE.patch("users", user_id, changes))})


@app.get("/api/admin/logs")
@require_auth("logs.read")
def admin_logs():
    category = request.args.get("category"); level = request.args.get("level")
    events = recent_logs(min(500, int(request.args.get("limit", 150))), category)
    if level: events = [x for x in events if x.get("level") == level.upper()]
    return jsonify({"ok": True, "data": events})


@app.get("/api/admin/sessions")
@require_auth("*")
def admin_sessions_list():
    items = []
    for session in sorted(STORE.all("sessions"), key=lambda x: x.get("created_at", ""), reverse=True)[:300]:
        clean = {k: v for k, v in session.items() if k not in {"csrf", "nonce"}}
        user = STORE.read("users", session.get("user_id", ""), {}) or {}
        clean["username"] = user.get("username", "—")
        items.append(clean)
    return jsonify({"ok": True, "data": items})


@app.delete("/api/admin/sessions/<session_id>")
@require_auth("*")
def admin_session_revoke(session_id: str):
    if not STORE.read("sessions", session_id): return json_error("الجلسة غير موجودة.", 404)
    STORE.patch("sessions", session_id, {"revoked": True, "revoked_at": now_iso(), "revoked_by": g.user["id"]})
    return jsonify({"ok": True})


@app.get("/api/admin/transcoding")
@require_auth("monitor.read")
def admin_transcoding_list():
    jobs = [x for x in STORE.all("jobs") if x.get("kind") == "transcode"]
    state_map = {"queued": "WAITING", "running": "ACTIVE", "completed": "COMPLETED", "failed": "FAILED"}
    for item in jobs: item["queue_state"] = state_map.get(item.get("status"), item.get("status", "WAITING").upper())
    return jsonify({"ok": True, "data": {"mode": SETTINGS["transcode_mode"], "maximum": SETTINGS["max_concurrent_transcodes"],
                    "cpu_limit": SETTINGS["cpu_transcode_limit"], "jobs": sorted(jobs, key=lambda x: x.get("created_at", ""), reverse=True)}})


@app.get("/api/admin/monitor")
@require_auth("monitor.read")
def admin_monitor():
    mem = psutil.virtual_memory(); disk = psutil.disk_usage(config.BASE_DIR); net = psutil.net_io_counters()
    io = psutil.disk_io_counters()
    return jsonify({"ok": True, "data": {"time": now_iso(), "cpu": psutil.cpu_percent(interval=.1), "ram": {"percent": mem.percent, "used": mem.used, "total": mem.total},
                    "disk": {"percent": disk.percent, "used": disk.used, "free": disk.free, "total": disk.total},
                    "disk_io": {"read": io.read_bytes if io else 0, "write": io.write_bytes if io else 0},
                    "network": {"sent": net.bytes_sent, "received": net.bytes_recv}, "cache": CACHE.stats()}})


@app.get("/api/admin/settings")
@require_auth("*")
def admin_settings_get():
    clean = dict(SETTINGS); clean["tmdb_api_key"] = "••••••••" if clean.get("tmdb_api_key") else ""
    return jsonify({"ok": True, "data": clean})


@app.patch("/api/admin/settings")
@require_auth("*")
def admin_settings_update():
    global SETTINGS
    body = request.get_json(silent=True) or {}; allowed = set(config.DEFAULT_SETTINGS)
    changes = {k: v for k, v in body.items() if k in allowed}
    if changes.get("tmdb_api_key") == "••••••••": changes.pop("tmdb_api_key", None)
    if "transcode_mode" in changes and changes["transcode_mode"] not in {"performance", "balanced", "safe"}:
        return json_error("وضع التحويل غير صالح.")
    if "stream_conflict_policy" in changes and changes["stream_conflict_policy"] not in {"reject", "terminate_old"}:
        return json_error("سياسة البث المتزامن غير صالحة.")
    if "cache_quotas_gb" in changes:
        if not isinstance(changes["cache_quotas_gb"], dict): return json_error("حصص الكاش غير صالحة.")
        try:
            changes["cache_quotas_gb"] = {kind: max(0, min(100000, float(changes["cache_quotas_gb"].get(kind, SETTINGS["cache_quotas_gb"].get(kind, 0))))) for kind in CACHE.kinds}
        except (TypeError, ValueError): return json_error("حصص الكاش غير صالحة.")
    SETTINGS = {**SETTINGS, **changes}; STORE.write("settings", "app", SETTINGS)
    log_event("system", "info", "Settings updated", user_id=g.user["id"], keys=list(changes))
    return jsonify({"ok": True, "data": {k: ("••••••••" if k == "tmdb_api_key" and v else v) for k, v in SETTINGS.items()}})


@app.get("/api/admin/tmdb/search")
@require_auth("tmdb.manage")
def admin_tmdb_search():
    key = SETTINGS.get("tmdb_api_key") or os.getenv("TMDB_API_KEY")
    if not key: return json_error("أضف TMDB API Key من الإعدادات.", 409, "tmdb_not_configured")
    query = request.args.get("q", "")[:120]; media_type = request.args.get("type", "multi")
    if media_type not in {"movie", "tv", "multi"}: media_type = "multi"
    try:
        response = requests.get(f"{config.TMDB_BASE_URL}/search/{media_type}", params={"api_key": key, "query": query, "language": SETTINGS["tmdb_language"]}, timeout=10)
        response.raise_for_status(); data = response.json()
        return jsonify({"ok": True, "data": data.get("results", [])[:20]})
    except requests.RequestException:
        return json_error("تعذر الاتصال بخدمة TMDB.", 502, "tmdb_unavailable")


@app.post("/api/admin/tmdb/apply/<content_id>")
@require_auth("tmdb.manage")
def admin_tmdb_apply(content_id: str):
    content = get_content(content_id); body = request.get_json(silent=True) or {}; tmdb_id = int(body.get("tmdb_id", 0)); tmdb_type = body.get("type", "movie")
    if not content or not tmdb_id or tmdb_type not in {"movie", "tv"}: return json_error("طلب غير صالح.")
    key = SETTINGS.get("tmdb_api_key") or os.getenv("TMDB_API_KEY")
    try:
        response = requests.get(f"{config.TMDB_BASE_URL}/{tmdb_type}/{tmdb_id}", params={"api_key": key, "language": SETTINGS["tmdb_language"], "append_to_response": "credits"}, timeout=10); response.raise_for_status(); meta = response.json()
    except requests.RequestException: return json_error("تعذر جلب بيانات TMDB.", 502)
    # Deliberately never create seasons/episodes from TMDB.
    changes = {"tmdb_id": tmdb_id, "title": meta.get("title") or meta.get("name") or content["title"], "original_title": meta.get("original_title") or meta.get("original_name"),
               "description": meta.get("overview"), "rating": meta.get("vote_average"), "release_date": meta.get("release_date") or meta.get("first_air_date"),
               "year": (meta.get("release_date") or meta.get("first_air_date") or "")[:4], "runtime": meta.get("runtime") or (meta.get("episode_run_time") or [None])[0],
               "genres": [x["name"] for x in meta.get("genres", [])], "poster": f"{config.TMDB_IMAGE_URL}/w780{meta['poster_path']}" if meta.get("poster_path") else content.get("poster"),
               "backdrop": f"{config.TMDB_IMAGE_URL}/original{meta['backdrop_path']}" if meta.get("backdrop_path") else content.get("backdrop"),
               "cast": [x.get("name") for x in meta.get("credits", {}).get("cast", [])[:12]], "updated_at": now_iso()}
    domain = "movies" if content["type"] == "movie" else "series"
    return jsonify({"ok": True, "data": STORE.patch(domain, content_id, changes)})


@app.get("/api/admin/skip-intro/<episode_id>")
@require_auth("library.read")
def admin_skip_get(episode_id: str):
    return jsonify({"ok": True, "data": STORE.read("skip_intro", episode_id, {})})


@app.post("/api/admin/skip-intro/<episode_id>/fetch")
@require_auth("library.write")
def admin_skip_fetch(episode_id: str):
    episode = STORE.read("episodes", episode_id)
    endpoint = str(SETTINGS.get("skip_intro_api_url", "")).strip()
    if not episode: return json_error("الحلقة غير موجودة.", 404)
    if not endpoint: return json_error("أضف Skip Intro API URL من الإعدادات.", 409, "skip_api_not_configured")
    series = STORE.read("series", episode.get("series_id", ""), {}) or {}
    try:
        response = requests.get(endpoint, params={"tmdb_id": series.get("tmdb_id"), "season": episode.get("season_number"), "episode": episode.get("episode_number")}, timeout=8)
        response.raise_for_status(); remote = response.json()
        values = {key: (float(remote[key]) if remote.get(key) is not None else None) for key in ("intro_start", "intro_end", "recap_start", "recap_end")}
    except (requests.RequestException, ValueError, TypeError, json.JSONDecodeError):
        return json_error("تعذر جلب بيانات التخطي من الخدمة الخارجية.", 502, "skip_api_unavailable")
    item = {"id": episode_id, "tmdb_id": series.get("tmdb_id"), "series_id": episode.get("series_id"),
            "season": episode.get("season_number"), "episode": episode.get("episode_number"), **values,
            "source": "external_api", "updated_at": now_iso()}
    STORE.write("skip_intro", episode_id, item)
    return jsonify({"ok": True, "data": item})


@app.put("/api/admin/skip-intro/<episode_id>")
@require_auth("library.write")
def admin_skip_save(episode_id: str):
    episode = STORE.read("episodes", episode_id)
    if not episode: return json_error("الحلقة غير موجودة.", 404)
    body = request.get_json(silent=True) or {}; item = {"id": episode_id, "tmdb_id": episode.get("tmdb_id"), "series_id": episode.get("series_id"),
        "season": episode.get("season_number"), "episode": episode.get("episode_number"), "intro_start": body.get("intro_start"), "intro_end": body.get("intro_end"),
        "recap_start": body.get("recap_start"), "recap_end": body.get("recap_end"), "updated_at": now_iso()}
    STORE.write("skip_intro", episode_id, item); return jsonify({"ok": True, "data": item})


@app.get("/api/admin/backups")
@require_auth("*")
def admin_backups_list():
    items = sorted(STORE.all("backups"), key=lambda x: x.get("created_at", ""), reverse=True)
    return jsonify({"ok": True, "data": [{k: v for k, v in x.items() if k != "path"} for x in items]})


@app.post("/api/admin/backup")
@require_auth("*")
def admin_backup():
    backup_id = f"backup-{dt.datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
    path = config.DATA_DIR / "backups" / f"{backup_id}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        included_domains = {"settings", "library", "movies", "series", "episodes", "sources", "users", "storage", "metadata", "skip_intro"}
        for file in config.DATA_DIR.rglob("*"):
            if not file.is_file() or file.name in {"secret.key", "credentials.key"}: continue
            relative = file.relative_to(config.DATA_DIR)
            if not relative.parts or relative.parts[0] not in included_domains: continue
            archive.write(file, relative)
    record = {"id": backup_id, "path": str(path), "size": path.stat().st_size, "created_at": now_iso(), "includes_cache": False}
    STORE.write("backups", backup_id, record); log_event("system", "info", "Backup created", backup_id=backup_id)
    return jsonify({"ok": True, "data": {k: v for k, v in record.items() if k != "path"}}), 201


@app.get("/api/admin/backup/<backup_id>/download")
@require_auth("*")
def admin_backup_download(backup_id: str):
    item = STORE.read("backups", backup_id)
    if not item or not Path(item.get("path", "")).is_file(): return json_error("النسخة غير موجودة.", 404)
    return send_file(item["path"], as_attachment=True, download_name=f"{backup_id}.zip")


@app.post("/api/admin/restore")
@require_auth("*")
def admin_restore():
    global SETTINGS
    upload = request.files.get("backup")
    if not upload or not upload.filename.lower().endswith(".zip"):
        return json_error("اختر ملف Backup بصيغة ZIP.")
    fd, temp_name = tempfile.mkstemp(suffix=".zip", dir=config.DATA_DIR / "backups")
    os.close(fd); upload.save(temp_name)
    restored = 0
    try:
        with zipfile.ZipFile(temp_name) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()]
            for member in members:
                parts = Path(member.filename).parts
                domain = "/".join(parts[:-1])
                if len(parts) not in {2, 3} or domain not in config.DATA_DOMAINS or domain in {"sessions", "backups"} or not parts[-1].endswith(".json"):
                    continue
                key = Path(parts[-1]).stem
                if not ID_RE.fullmatch(key): continue
                value = json.loads(archive.read(member).decode("utf-8"))
                STORE.write(domain, key, value); restored += 1
        SETTINGS = load_settings()
        scan = JOBS.enqueue("library_scan", {})
        log_event("system", "warning", "Backup restored", restored=restored, user_id=g.user["id"])
        return jsonify({"ok": True, "data": {"restored": restored, "rebuild_job": scan}})
    except (zipfile.BadZipFile, json.JSONDecodeError):
        return json_error("ملف النسخة غير صالح.", 422)
    finally:
        with contextlib.suppress(FileNotFoundError): os.unlink(temp_name)


# --------------------------------------------------------------------------------------
# First-boot seed. It gives the UI meaningful metadata but no fake playable source.
# --------------------------------------------------------------------------------------
def seed_data() -> None:
    if not STORE.all("users"):
        admin_password = os.getenv("STREAM_ADMIN_PASSWORD", "Admin@12345")
        user = {"id": "usr-admin", "username": "admin", "display_name": "مدير المنصة", "password_hash": generate_password_hash(admin_password, method="scrypt"),
                "role": "super_admin", "enabled": True, "favorites": [], "progress": {}, "created_at": now_iso(), "must_change_password": "STREAM_ADMIN_PASSWORD" not in os.environ, "max_active_streams": 3}
        STORE.write("users", user["id"], user)
    if not STORE.all("movies"):
        movies = [
            ("mov-dune", "كثيب: الجزء الثاني", "Dune: Part Two", "رحلة ملحمية بين الرمال والمصير، حيث يواجه بول أتريدس اختياراً سيغيّر مستقبل الكون.", "2024", 8.3, ["خيال علمي", "مغامرة"], "/1pdfLvkbY9ohJlCjQH2CZjjYVvJ.jpg", True),
            ("mov-oppenheimer", "أوبنهايمر", "Oppenheimer", "قصة العالم الذي قاد مشروعاً غيّر مسار التاريخ، والثمن الإنساني لاكتشافه.", "2023", 8.1, ["دراما", "تاريخ"], "/8Gxv8gSFCU0XGDykEGv7zR1n2ua.jpg", False),
            ("mov-interstellar", "بين النجوم", "Interstellar", "فريق من المستكشفين يعبر بوابة في الفضاء بحثاً عن مستقبل جديد للبشرية.", "2014", 8.7, ["خيال علمي", "دراما"], "/gEU2QniE6E77NI6lCU6MxlNBvIx.jpg", False),
            ("mov-batman", "ذا باتمان", "The Batman", "فارس غوثام يطارد لغزاً يقوده إلى أعماق الفساد في المدينة.", "2022", 7.7, ["جريمة", "إثارة"], "/74xTEgt7R36Fpooo50r9T25onhq.jpg", False),
            ("mov-arrival", "الوصول", "Arrival", "خبيرة لغويات تحاول فهم زوار غامضين قبل أن يدخل العالم في صراع.", "2016", 7.9, ["خيال علمي", "غموض"], "/x2FJsf1ElAgr63Y3PNPtJrcmpoe.jpg", False),
            ("mov-bladerunner", "بليد رانر 2049", "Blade Runner 2049", "اكتشاف مدفون منذ زمن يقود شرطياً إلى سر يهدد ما تبقى من المجتمع.", "2017", 8.0, ["خيال علمي", "إثارة"], "/gajva2L0rPYkEWjzgFlBXCAVBE5.jpg", False),
        ]
        for i, row in enumerate(movies):
            mid, title, original, desc, year, rating, genres, poster_path, featured = row
            STORE.write("movies", mid, {"id": mid, "type": "movie", "title": title, "original_title": original, "description": desc, "year": year,
                "rating": rating, "genres": genres, "runtime": 150 - i * 7, "poster": f"{config.TMDB_IMAGE_URL}/w780{poster_path}",
                "backdrop": f"{config.TMDB_IMAGE_URL}/original{poster_path}", "featured": featured, "trending": i < 4, "popular": True,
                "recommended": i % 2 == 0, "recently_added": i < 3, "published": True, "created_at": (dt.datetime.now(UTC) - dt.timedelta(days=i)).isoformat()})
    if not STORE.all("series"):
        series_rows = [
            ("ser-shogun", "شوغون", "Shōgun", "في اليابان الإقطاعية، تتقاطع مصائر قائد طموح وبحّار غريب وامرأة ذات مهمة مصيرية.", "2024", 8.6, ["دراما", "تاريخ"], "/7O4iVfOMQmdCSxhOg1WnzG1AgYT.jpg"),
            ("ser-breakingbad", "اختلال ضال", "Breaking Bad", "مدرس كيمياء يغيّر حياته بعد تشخيص قاسٍ، وتجرّه اختياراته إلى عالم الجريمة.", "2008", 9.5, ["جريمة", "دراما"], "/3xnWaLQjelJDDF7LT1WBo6f4BRe.jpg"),
            ("ser-lastofus", "ذا لاست أوف أس", "The Last of Us", "رحلة خطرة عبر عالم تغيّر بالكامل، تنشأ خلالها رابطة غير متوقعة.", "2023", 8.7, ["دراما", "مغامرة"], "/uKvVjHNqB5VmOrdxqAt2F7J78ED.jpg"),
            ("ser-dark", "دارك", "Dark", "اختفاء طفل يكشف أسرار أربع عائلات ولغزاً يمتد عبر الزمن.", "2017", 8.8, ["غموض", "خيال علمي"], "/apbrbWs8M9lyOpJYU5WXrpFbk1Z.jpg"),
        ]
        for i, row in enumerate(series_rows):
            sid, title, original, desc, year, rating, genres, poster_path = row
            STORE.write("series", sid, {"id": sid, "type": "series", "title": title, "original_title": original, "description": desc, "year": year,
                "rating": rating, "genres": genres, "poster": f"{config.TMDB_IMAGE_URL}/w780{poster_path}", "backdrop": f"{config.TMDB_IMAGE_URL}/original{poster_path}",
                "featured": False, "trending": True, "popular": i < 3, "recommended": True, "published": True, "created_at": (dt.datetime.now(UTC) - dt.timedelta(days=i + 2)).isoformat()})
            available_seasons = [1, 2, 4] if sid == "ser-dark" else [1]
            for season in available_seasons:
                for ep_no in range(1, 5):
                    eid = f"ep-{sid.removeprefix('ser-')}-s{season:02}e{ep_no:02}"
                    STORE.write("episodes", eid, {"id": eid, "type": "episode", "series_id": sid, "title": f"الحلقة {ep_no}", "season_number": season,
                        "episode_number": ep_no, "description": f"الحلقة {ep_no} من الموسم {season}.", "runtime": 48 + ep_no, "poster": f"{config.TMDB_IMAGE_URL}/w780{poster_path}",
                        "published": True, "created_at": (dt.datetime.now(UTC) - dt.timedelta(hours=i * 12 + ep_no)).isoformat()})
    if not STORE.read("storage", "stg-local"):
        STORE.write("storage", "stg-local", {"id": "stg-local", "name": "Local SSD", "protocol": "LOCAL", "host": "localhost", "port": 0,
            "username": "", "password_enc": "", "remote_path": str(config.MEDIA_DIR), "enabled": True, "priority": 1, "purpose": "primary",
            "status": "online", "last_check": now_iso(), "created_at": now_iso(), "updated_at": now_iso()})


seed_data()

if __name__ == "__main__":
    log_event("system", "info", "Application started", host=config.HOST, port=config.PORT)
    app.run(host=config.HOST, port=config.PORT, debug=config.DEBUG, threaded=True)
