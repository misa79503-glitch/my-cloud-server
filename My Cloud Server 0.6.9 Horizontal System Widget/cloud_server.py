from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import mimetypes
import hmac
import json
import logging
import logging.handlers
import os
import re
import socket
import traceback
import secrets
import shutil
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote
from urllib.request import urlopen
from urllib.error import URLError

import psutil
import uvicorn
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from config_store import store
from branding import brand_png_bytes, normalize_accent

APP_NAME = "My Cloud Server"
APP_VERSION = "0.6.9"
HOST = "127.0.0.1"  # Deliberately loopback-only; Tailscale Serve is the remote entry point.
PORT = 8765
MAX_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024  # 10 GiB per file for this build.
SESSION_SECONDS = 60 * 60 * 24 * 14

app = FastAPI(title=APP_NAME, docs_url=None, redoc_url=None, openapi_url=None)

@app.on_event("startup")
def _startup_housekeeping():
    _cleanup_trash()
    def worker():
        while True:
            time.sleep(6 * 60 * 60)
            try:
                _cleanup_trash()
            except Exception:
                logging.getLogger("mycloud").exception("Trash cleanup failed")
    threading.Thread(target=worker, name="mcs-trash-cleanup", daemon=True).start()



# ---- Paths and storage pool -------------------------------------------------

def _root(index: int) -> Path:
    roots = store.roots()
    if index < 0 or index >= len(roots):
        raise HTTPException(400, "Неизвестное хранилище.")
    root = roots[index].resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _safe_path(root: Path, relative: str, *, allow_root: bool = True) -> Path:
    relative = (relative or "").replace("\\", "/")
    if relative.startswith("/") or re.match(r"^[A-Za-z]:", relative):
        raise HTTPException(400, "Недопустимый путь.")
    parts = [p for p in relative.split("/") if p not in ("", ".")]
    if any(p.casefold() == TRASH_DIRNAME.casefold() for p in parts):
        raise HTTPException(403, "Внутреннее хранилище корзины недоступно напрямую.")
    if any(p == ".." for p in parts):
        raise HTTPException(400, "Недопустимый путь.")
    target = root.joinpath(*parts)
    try:
        resolved = target.resolve(strict=False)
        resolved.relative_to(root.resolve())
    except (OSError, ValueError):
        raise HTTPException(400, "Путь выходит за пределы хранилища.")
    if not allow_root and resolved == root.resolve():
        raise HTTPException(400, "Операция с корнем хранилища запрещена.")
    return resolved


def _volume_id(path: Path) -> str:
    if os.name == "nt":
        return path.drive.upper() or str(path.anchor).upper()
    try:
        return str(path.stat().st_dev)
    except OSError:
        return str(path)


_STORAGE_CACHE_LOCK = threading.Lock()
_STORAGE_CACHE: dict[str, Any] = {"key": (), "time": 0.0, "value": None}
_STORAGE_CACHE_TTL = 4.0


def _storage_info() -> dict[str, Any]:
    roots = store.roots()
    key = tuple(str(root) for root in roots)
    now = time.monotonic()
    with _STORAGE_CACHE_LOCK:
        cached = _STORAGE_CACHE.get("value")
        if cached is not None and _STORAGE_CACHE.get("key") == key and now - _STORAGE_CACHE.get("time", 0.0) < _STORAGE_CACHE_TTL:
            # Return fresh containers so response serialization/callers cannot mutate the cache.
            return {"roots": [dict(item) for item in cached["roots"]],
                    "total": cached["total"], "used": cached["used"], "free": cached["free"]}

    listed = []
    total = used = free = 0
    volumes: dict[str, Any] = {}
    for i, root in enumerate(roots):
        root.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(root)
        listed.append({"id": i, "path": str(root), "name": root.name or str(root),
                       "total": usage.total, "used": usage.used, "free": usage.free})
        volumes[_volume_id(root)] = {"total": usage.total, "used": usage.used, "free": usage.free}
    for volume in volumes.values():
        total += volume["total"]
        used += volume["used"]
        free += volume["free"]
    result = {"roots": listed, "total": total, "used": used, "free": free}
    with _STORAGE_CACHE_LOCK:
        _STORAGE_CACHE.update({"key": key, "time": time.monotonic(), "value": result})
    return {"roots": [dict(item) for item in listed], "total": total, "used": used, "free": free}


def _invalidate_storage_cache() -> None:
    with _STORAGE_CACHE_LOCK:
        _STORAGE_CACHE["time"] = 0.0


def _pick_root() -> int:
    roots = store.roots()
    if not roots:
        raise HTTPException(500, "Не настроено хранилище.")
    return max(range(len(roots)), key=lambda i: shutil.disk_usage(roots[i]).free)


_FILE_COUNT_LOCK = threading.Lock()
_FILE_COUNT_CACHE: dict[str, Any] = {"value": None, "time": 0.0, "refreshing": False, "generation": 0}
_FILE_COUNT_CACHE_TTL = 45.0


def _scan_file_count(generation: int) -> None:
    count = 0
    try:
        # os.scandir reuses directory-entry metadata and is noticeably faster than
        # Path-based os.walk on large pools. Symlinks/junctions are never followed.
        pending = list(store.roots())
        while pending:
            folder = pending.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.name == TRASH_DIRNAME:
                                continue
                            if entry.is_symlink():
                                continue
                            info = entry.stat(follow_symlinks=False)
                            if os.name == "nt" and (getattr(info, "st_file_attributes", 0) & 0x400):
                                continue  # Windows reparse point / junction.
                            if entry.is_dir(follow_symlinks=False):
                                pending.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False) and not entry.name.endswith(".uploading"):
                                count += 1
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        # Counting is informational only; a bad/removed disk must not affect API availability.
        pass
    finally:
        with _FILE_COUNT_LOCK:
            if _FILE_COUNT_CACHE["generation"] == generation:
                _FILE_COUNT_CACHE["value"] = count
                _FILE_COUNT_CACHE["time"] = time.monotonic()
            _FILE_COUNT_CACHE["refreshing"] = False


def _count_files() -> int | None:
    now = time.monotonic()
    start_scan = False
    with _FILE_COUNT_LOCK:
        if (_FILE_COUNT_CACHE["value"] is None or
                now - _FILE_COUNT_CACHE["time"] > _FILE_COUNT_CACHE_TTL) and not _FILE_COUNT_CACHE["refreshing"]:
            _FILE_COUNT_CACHE["refreshing"] = True
            start_scan = True
        value = _FILE_COUNT_CACHE["value"]
        generation = _FILE_COUNT_CACHE["generation"]
    if start_scan:
        threading.Thread(target=_scan_file_count, args=(generation,),
                         name="MyCloudFileCounter", daemon=True).start()
    return value


def _file_count_scanning() -> bool:
    with _FILE_COUNT_LOCK:
        return bool(_FILE_COUNT_CACHE["refreshing"])


def _invalidate_file_count() -> None:
    with _FILE_COUNT_LOCK:
        _FILE_COUNT_CACHE["generation"] += 1
        _FILE_COUNT_CACHE["time"] = 0.0


def _human_size(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024 or unit == "PB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PB"


def _safe_filename(name: str) -> str:
    # Strip both POSIX and Windows path components and invalid Windows characters.
    name = name.replace("\\", "/").split("/")[-1].strip().strip(".")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    if not name or name in {".", ".."}:
        name = "upload.bin"
    if name.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        name = "_" + name
    return name[:180]


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(1, 10000):
        candidate = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise HTTPException(500, "Не удалось подобрать свободное имя файла.")



# ---- Shared recycle bin and persistent session registry --------------------
TRASH_DIRNAME = ".mcs_trash"
TRASH_RETENTION_DAYS = 10
_SESSION_LOCK = threading.RLock()
_SESSION_FILE = store.directory / "sessions.json"


def _read_session_registry() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_SESSION_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _write_session_registry(data: dict[str, dict[str, Any]]) -> None:
    _SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _SESSION_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(_SESSION_FILE)


def _register_session(sid: str, username: str, request: Request, now: int) -> None:
    with _SESSION_LOCK:
        data = _read_session_registry()
        now_epoch = int(now)
        data = {key: value for key, value in data.items()
                if int(value.get("expires_at", 0)) > now_epoch and
                now_epoch - int(value.get("last_seen", value.get("created_at", 0))) < 30 * 86400}
        data[sid] = {
            "sid": sid, "username": username, "created_at": now,
            "last_seen": now, "expires_at": now + SESSION_SECONDS,
            "ip": request.client.host if request.client else "unknown",
            "user_agent": request.headers.get("user-agent", "")[:220],
            "revoked": False,
        }
        _write_session_registry(data)


def _touch_session(sid: str, now: int | None = None) -> None:
    if not sid:
        return
    with _SESSION_LOCK:
        data = _read_session_registry()
        item = data.get(sid)
        if item and not item.get("revoked"):
            item["last_seen"] = int(now or time.time())
            _write_session_registry(data)


def _trash_dir(root: Path) -> Path:
    return root / TRASH_DIRNAME


def _trash_index(root: Path) -> Path:
    return _trash_dir(root) / "index.json"


def _load_trash_index(root: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(_trash_index(root).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError, json.JSONDecodeError):
        return []


def _save_trash_index(root: Path, items: list[dict[str, Any]]) -> None:
    folder = _trash_dir(root)
    folder.mkdir(parents=True, exist_ok=True)
    path = _trash_index(root)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _cleanup_trash() -> int:
    cutoff = time.time() - TRASH_RETENTION_DAYS * 86400
    removed = 0
    for root in store.roots():
        folder = _trash_dir(root)
        if not folder.exists():
            continue
        kept = []
        for item in _load_trash_index(root):
            try:
                deleted_at = float(item.get("deleted_at_epoch", 0))
                payload = folder / str(item.get("stored_name", ""))
                if deleted_at <= cutoff:
                    if payload.is_dir():
                        shutil.rmtree(payload, ignore_errors=True)
                    else:
                        payload.unlink(missing_ok=True)
                    removed += 1
                elif payload.exists():
                    kept.append(item)
            except (OSError, ValueError, TypeError):
                kept.append(item)
        _save_trash_index(root, kept)
    if removed:
        _invalidate_file_count()
        _invalidate_storage_cache()
    return removed


def _trash_item(root_index: int, relative_path: str, actor: dict[str, Any]) -> dict[str, Any]:
    root = _root(root_index)
    target = _safe_path(root, relative_path, allow_root=False)
    if not target.exists():
        raise HTTPException(404, "Объект не найден.")
    if target.is_dir() and any(target.iterdir()):
        raise HTTPException(409, "Папка не пустая. Перемести её содержимое в корзину отдельно.")
    info = target.stat()
    was_dir = target.is_dir()
    original_name = target.name
    owner = store.file_owner(target) if not was_dir else None
    stored_name = uuid.uuid4().hex
    trash = _trash_dir(root)
    trash.mkdir(parents=True, exist_ok=True)
    stored = trash / stored_name
    try:
        shutil.move(str(target), str(stored))
    except OSError as exc:
        raise HTTPException(500, f"Не удалось переместить объект в корзину: {exc}")
    item = {
        "id": stored_name, "stored_name": stored_name,
        "root": root_index, "original_path": relative_path.replace("\\", "/"),
        "name": original_name, "is_dir": was_dir,
        "size": 0 if was_dir else int(info.st_size),
        "deleted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "deleted_at_epoch": time.time(),
        "deleted_by": actor.get("username", ""),
        "deleted_by_name": actor.get("display_name", actor.get("username", "")),
        "original_owner": owner.get("username") if owner else actor.get("username"),
    }
    items = _load_trash_index(root)
    items.append(item)
    _save_trash_index(root, items)
    if not item["is_dir"]:
        store.remove_file_owner(target)
    store.add_transfer("В корзину", target.name, item["size"], actor=actor["username"], path=relative_path)
    _invalidate_file_count()
    _invalidate_storage_cache()
    return item



# ---- Authentication --------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _session_secret() -> bytes:
    return bytes.fromhex(store.get_signing_key())


def _cookie_is_secure(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    host = request.headers.get("x-forwarded-host", request.headers.get("host", "")).lower()
    return forwarded == "https" or request.url.scheme == "https" or ".ts.net" in host


def _make_session(request: Request, response: Response, username: str = "admin") -> str:
    csrf = secrets.token_urlsafe(24)
    now = int(time.time())
    account = store.get_account(username) or {"username": username, "role": "user", "session_version": 0}
    sid = secrets.token_urlsafe(24)
    normalized_username = account.get("username", username)
    _register_session(sid, normalized_username, request, now)
    payload = {"iat": now, "exp": now + SESSION_SECONDS, "csrf": csrf, "sid": sid,
               "username": normalized_username,
               "role": account.get("role", "user"),
               "sv": int(account.get("session_version", 0))}
    raw = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = _b64(hmac.new(_session_secret(), raw.encode("ascii"), hashlib.sha256).digest())
    token = raw + "." + signature
    secure = _cookie_is_secure(request)
    response.set_cookie("mcs_session", token, max_age=SESSION_SECONDS, httponly=True,
                        secure=secure, samesite="strict", path="/")
    response.set_cookie("mcs_csrf", csrf, max_age=SESSION_SECONDS, httponly=False,
                        secure=secure, samesite="strict", path="/")
    return csrf


def _read_session(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get("mcs_session", "")
    try:
        raw, sig = token.split(".", 1)
        expected = hmac.new(_session_secret(), raw.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(sig)):
            return None
        payload = json.loads(_unb64(raw).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        sid = str(payload.get("sid") or "")
        if sid:
            with _SESSION_LOCK:
                record = _read_session_registry().get(sid)
            if not record or record.get("revoked") or int(record.get("expires_at", 0)) < int(time.time()):
                return None
        return payload
    except (ValueError, TypeError, json.JSONDecodeError, KeyError):
        return None


def _require_csrf(request: Request) -> None:
    cookie = request.cookies.get("mcs_csrf", "")
    header = request.headers.get("x-csrf-token", "")
    session = _read_session(request)
    if not session or not cookie or not header:
        raise HTTPException(403, "CSRF-проверка не пройдена. Обнови страницу и попробуй снова.")
    if not (hmac.compare_digest(cookie, header) and hmac.compare_digest(cookie, str(session.get("csrf", "")))):
        raise HTTPException(403, "CSRF-проверка не пройдена.")


def _require_auth(request: Request) -> dict[str, Any]:
    if not store.admin_configured():
        raise HTTPException(401, "Сначала создай пароль администратора.")
    session = _read_session(request)
    if not session:
        raise HTTPException(401, "Требуется вход.")
    username = str(session.get("username") or "admin")
    account = store.get_account(username)
    if not account or not account.get("active", True):
        raise HTTPException(401, "Аккаунт отключён или удалён.")
    if int(session.get("sv", 0)) != int(account.get("session_version", 0)):
        raise HTTPException(401, "Сессия устарела. Войди снова.")
    _touch_session(str(session.get("sid") or ""))
    return {"username": account.get("username", username),
            "display_name": account.get("display_name", username),
            "role": account.get("role", "user"),
            "session_version": int(account.get("session_version", 0)),
            "sid": str(session.get("sid") or "")}


def _require_admin(user: dict[str, Any] = Depends(_require_auth)) -> dict[str, Any]:
    if user.get("role") != "admin":
        raise HTTPException(403, "Это действие доступно только администраторам.")
    return user


_login_attempts: dict[str, deque[float]] = defaultdict(deque)
_login_lock = threading.Lock()
_upload_lock = threading.Lock()


def _login_is_limited(ip: str, username: str = "") -> bool:
    now = time.time()
    keys = [ip, f"{ip}|{username.casefold()}"]
    with _login_lock:
        limited = False
        for key in keys:
            attempts = _login_attempts[key]
            while attempts and now - attempts[0] > 600:
                attempts.popleft()
            limited = limited or len(attempts) >= 8
        return limited


def _record_failed_login(ip: str, username: str = "") -> None:
    now = time.time()
    with _login_lock:
        _login_attempts[ip].append(now)
        _login_attempts[f"{ip}|{username.casefold()}"].append(now)


def _clear_login_attempts(ip: str, username: str = "") -> None:
    with _login_lock:
        _login_attempts.pop(ip, None)
        _login_attempts.pop(f"{ip}|{username.casefold()}", None)


# ---- Media previews and thumbnails -----------------------------------------

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".tif", ".tiff"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".wma"}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".ogv", ".mov", ".m4v"}
PDF_EXTENSIONS = {".pdf"}


def _file_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    if suffix in AUDIO_EXTENSIONS:
        return "audio"
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    if suffix in PDF_EXTENSIONS:
        return "pdf"
    if suffix == ".exe":
        return "installer"
    if suffix in {".iso", ".cso", ".img", ".vhd", ".vhdx", ".dmg", ".bin", ".cue", ".chd", ".gcz", ".wbfs"}:
        return "disk_image"
    if suffix in {".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".zst"}:
        return "archive"
    if suffix in {".doc", ".docx", ".odt", ".rtf"}:
        return "document"
    if suffix in {".xls", ".xlsx", ".csv", ".ods"}:
        return "spreadsheet"
    if suffix in {".ppt", ".pptx", ".odp"}:
        return "presentation"
    return "file"


def _audio_cover_bytes(path: Path) -> bytes | None:
    """Return embedded artwork from common MP3, FLAC, OGG and MP4 audio tags."""
    try:
        from mutagen import File as MutagenFile
        from mutagen.flac import Picture

        audio = MutagenFile(str(path))
        if audio is None:
            return None

        pictures = getattr(audio, "pictures", None) or []
        if pictures:
            return pictures[0].data

        tags = getattr(audio, "tags", None)
        if not tags:
            return None

        # MP4/M4A artwork.
        covr = tags.get("covr") if hasattr(tags, "get") else None
        if covr:
            return bytes(covr[0])

        # ID3 APIC frames.
        values = tags.values() if hasattr(tags, "values") else []
        for value in values:
            if getattr(value, "FrameID", "") == "APIC" and getattr(value, "data", None):
                return value.data

        # Ogg/Vorbis comments can store a base64-encoded FLAC picture block.
        encoded = None
        for key in ("metadata_block_picture", "METADATA_BLOCK_PICTURE"):
            values = tags.get(key) if hasattr(tags, "get") else None
            if values:
                encoded = values[0]
                break
        if encoded:
            picture = Picture(base64.b64decode(encoded))
            return picture.data
    except Exception:
        return None
    return None


def _make_thumbnail(source: bytes) -> bytes:
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(source)) as original:
        image = ImageOps.exif_transpose(original)
        image.thumbnail((112, 112), Image.Resampling.LANCZOS)
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA")
        output = io.BytesIO()
        image.save(output, format="WEBP", quality=78, method=4)
        return output.getvalue()


# ---- Request models --------------------------------------------------------

class Credentials(BaseModel):
    password: str = Field(min_length=6, max_length=256)


class LoginCredentials(BaseModel):
    username: str = Field(default="admin", min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=256)


class CreateAccountRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    display_name: str = Field(default="", max_length=48)
    password: str = Field(min_length=6, max_length=256)
    role: str = Field(default="user", pattern=r"^(user|admin)$")


class AccountActiveRequest(BaseModel):
    active: bool


class ChangePassword(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=6, max_length=256)


class PathRequest(BaseModel):
    root: int = 0
    path: str = ""


class FolderRequest(BaseModel):
    root: int = 0
    path: str = ""
    name: str = Field(min_length=1, max_length=120)


class AccentRequest(BaseModel):
    accent: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")


class AppearanceRequest(BaseModel):
    accent: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    density: str = Field(pattern=r"^(compact|comfortable|spacious)$")
    font_size: str = Field(pattern=r"^(small|normal|large)$")
    radius: str = Field(pattern=r"^(sharp|soft|round)$")
    file_view: str = Field(pattern=r"^(list|cards)$")
    style_mode: str = Field(default="glass", pattern=r"^(glass|classic|minimal)$")
    text_color: str = Field(default="#F4F4F5", pattern=r"^#[0-9a-fA-F]{6}$")
    subtext_color: str = Field(default="#9999A4", pattern=r"^#[0-9a-fA-F]{6}$")
    button_color: str = Field(default="#8B5CF6", pattern=r"^#[0-9a-fA-F]{6}$")


# ---- HTTP application ------------------------------------------------------

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN" if request.url.path == "/api/preview" else "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    # Authenticated thumbnails may be reused briefly by the same browser session;
    # all other pages and API responses remain non-cacheable.
    if request.url.path == "/api/thumbnail" and response.status_code == 200:
        response.headers["Cache-Control"] = "private, max-age=120"
    else:
        response.headers["Cache-Control"] = "no-store"
    frame_policy = "'self'" if request.url.path == "/api/preview" else "'none'"
    response.headers["Content-Security-Policy"] = f"default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; frame-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors {frame_policy}"
    return response


def _web_dir() -> Path:
    """Find bundled web assets in source, PyInstaller one-file, or installed layouts."""
    import sys
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "web")
    candidates.extend([
        Path(__file__).resolve().parent / "web",
        Path(sys.executable).resolve().parent / "web",
        Path.cwd() / "web",
    ])
    checked: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            marker = str(resolved).casefold()
            if marker in seen:
                continue
            seen.add(marker)
            checked.append(str(resolved))
            if (resolved / "index.html").is_file():
                return resolved
        except OSError:
            continue
    detail = " | ".join(checked)
    logging.getLogger("mycloud").error("Web assets missing. Checked: %s", detail)
    raise FileNotFoundError("Не найдена папка web с index.html. Проверены пути: " + detail)


@lru_cache(maxsize=1)
def _cached_index_html() -> str:
    try:
        return (_web_dir() / "index.html").read_text(encoding="utf-8")
    except OSError as exc:
        logging.getLogger("mycloud").exception("Cannot load web interface: %s", exc)
        return ("<h1>My Cloud Server</h1><p>Web interface files are missing.</p>"
                "<p>Проверьте папку web рядом с приложением или переустановите файлы интерфейса.</p>")


@app.get("/", response_class=HTMLResponse)
async def index():
    content = _cached_index_html()
    return HTMLResponse(content, status_code=200 if "web interface files are missing" not in content else 500)


@app.get("/manifest.webmanifest")
async def pwa_manifest(accent: str | None = None):
    # The manifest is generated from the saved accent so new installs receive
    # the current black + accent cloud icon. Existing home-screen icons may
    # need to be removed and re-added by the OS after a color change.
    saved_accent = store.get_accent()
    icon_accent = normalize_accent(accent or saved_accent)
    encoded_accent = quote(icon_accent, safe="")
    version_tag = icon_accent.lstrip("#")
    manifest = {
        "id": "/",
        "name": "My Cloud Server",
        "short_name": "My Cloud",
        "description": "Личное домашнее облако My Cloud Server",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["standalone", "minimal-ui"],
        "background_color": "#000000",
        "theme_color": "#000000",
        "orientation": "any",
        "icons": [
            {"src": f"/branding/icon.png?size=192&accent={encoded_accent}&v={version_tag}", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": f"/branding/icon.png?size=512&accent={encoded_accent}&v={version_tag}", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            {"src": f"/branding/icon.png?size=180&accent={encoded_accent}&v={version_tag}", "sizes": "180x180", "type": "image/png", "purpose": "any"},
        ],
    }
    return Response(content=json.dumps(manifest, ensure_ascii=False), media_type="application/manifest+json",
                    headers={"Cache-Control": "no-store"})


@lru_cache(maxsize=24)
def _cached_brand_png(accent: str, size: int) -> bytes:
    return brand_png_bytes(accent, size)


@app.get("/branding/icon.png")
def dynamic_brand_icon(size: int = 512, accent: str | None = None):
    if size not in {64, 180, 192, 256, 512}:
        raise HTTPException(400, "Поддерживаются размеры иконки 64, 180, 192, 256 и 512 пикселей.")
    saved_accent = store.get_accent()
    icon_accent = normalize_accent(accent or saved_accent)
    return Response(content=_cached_brand_png(icon_accent, size), media_type="image/png",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@app.get("/sw.js")
async def pwa_service_worker():
    worker_path = _web_dir() / "sw.js"
    return FileResponse(worker_path, media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/icons/ui/{icon_name}")
async def ui_icon(icon_name: str):
    allowed = {"optical-disc.png", "hard-drive.png", "floppy-disk.png", "cpu.png", "memory.png", "wifi.png", "gpu.png", "folder.png", "7z.png", "zip.png", "exe.png"}
    if icon_name not in allowed:
        raise HTTPException(404, "Иконка не найдена.")
    icon_path = _web_dir() / "icons" / "ui" / icon_name
    if not icon_path.is_file():
        raise HTTPException(404, "Файл иконки не найден.")
    return FileResponse(icon_path, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/icons/{icon_name}")
async def pwa_icon(icon_name: str):
    if icon_name not in {"icon-192.png", "icon-512.png", "apple-touch-icon.png"}:
        raise HTTPException(404, "Иконка не найдена.")
    icon_path = _web_dir() / "icons" / icon_name
    return FileResponse(icon_path, media_type="image/png")


@app.get("/api/ping")
async def ping():
    return {"app": APP_NAME, "version": APP_VERSION, "status": "online"}


@app.get("/api/auth/status")
async def auth_status(request: Request):
    session = _read_session(request)
    current_user = None
    if session:
        username = str(session.get("username") or "admin")
        account = store.get_account(username)
        if account and account.get("active", True) and int(session.get("sv", 0)) == int(account.get("session_version", 0)):
            current_user = {"username": account.get("username", username),
                            "display_name": account.get("display_name", username),
                            "role": account.get("role", "user")}
    return {"setup_required": not store.admin_configured(), "authenticated": bool(current_user),
            "current_user": current_user, "accent": store.get_accent()}


@app.post("/api/setup")
def setup(credentials: Credentials, request: Request):
    # First-time account creation is allowed only from the local browser, never via tailnet.
    incoming_host = request.headers.get("x-forwarded-host", request.headers.get("host", "")).lower()
    if ".ts.net" in incoming_host:
        raise HTTPException(403, "Первоначальную настройку выполни на самом компьютере.")
    if store.admin_configured():
        raise HTTPException(409, "Пароль администратора уже создан.")
    if len(credentials.password) < 6:
        raise HTTPException(400, "Пароль должен содержать не менее 6 символов.")
    store.set_password(credentials.password)
    store.update(admin_created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    response = JSONResponse({"ok": True, "message": "Пароль администратора создан."})
    _make_session(request, response, "admin")
    return response


@app.post("/api/login")
def login(credentials: LoginCredentials, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    username = credentials.username.strip().casefold()
    if _login_is_limited(client_ip, username):
        raise HTTPException(429, "Слишком много попыток. Подожди 10 минут.")
    if not store.verify_account_password(username, credentials.password):
        _record_failed_login(client_ip, username)
        raise HTTPException(401, "Неверный логин или пароль.")
    _clear_login_attempts(client_ip, username)
    account = store.get_account(username)
    response = JSONResponse({"ok": True, "user": {"username": account["username"],
                           "display_name": account.get("display_name", username), "role": account.get("role", "user")}})
    _make_session(request, response, username)
    store.record_activity("Вход", "Вход в облако", 0, actor=username, details=f"IP {client_ip}")
    return response


@app.post("/api/logout")
async def logout(request: Request, _user=Depends(_require_auth)):
    _require_csrf(request)
    sid = str(_user.get("sid") or "")
    if sid:
        with _SESSION_LOCK:
            registry = _read_session_registry()
            if sid in registry:
                registry[sid]["revoked"] = True
                _write_session_registry(registry)
    response = JSONResponse({"ok": True})
    response.delete_cookie("mcs_session", path="/")
    response.delete_cookie("mcs_csrf", path="/")
    return response


@app.get("/api/sessions")
def list_sessions(request: Request, _user=Depends(_require_auth)):
    current_sid = _user.get("sid", "")
    with _SESSION_LOCK:
        registry = _read_session_registry()
    now = int(time.time())
    visible = []
    for sid, item in registry.items():
        if item.get("revoked") or int(item.get("expires_at", 0)) <= now:
            continue
        if _user.get("role") != "admin" and item.get("username", "").casefold() != _user["username"].casefold():
            continue
        account = store.get_account(str(item.get("username", ""))) or {}
        visible.append({
            "sid": sid, "username": item.get("username", ""),
            "display_name": account.get("display_name", item.get("username", "")),
            "ip": item.get("ip", ""), "user_agent": item.get("user_agent", ""),
            "created_at": datetime.fromtimestamp(int(item.get("created_at", now)), timezone.utc).isoformat(),
            "last_seen": datetime.fromtimestamp(int(item.get("last_seen", now)), timezone.utc).isoformat(),
            "current": sid == current_sid,
        })
    visible.sort(key=lambda x: x["last_seen"], reverse=True)
    return {"sessions": visible, "scope": "all" if _user.get("role") == "admin" else "own"}


class SessionRevokeRequest(BaseModel):
    sid: str


@app.post("/api/sessions/revoke")
def revoke_session(payload: SessionRevokeRequest, request: Request, _user=Depends(_require_auth)):
    _require_csrf(request)
    with _SESSION_LOCK:
        registry = _read_session_registry()
        item = registry.get(payload.sid)
        if not item:
            raise HTTPException(404, "Сессия не найдена.")
        if _user.get("role") != "admin" and item.get("username", "").casefold() != _user["username"].casefold():
            raise HTTPException(403, "Нельзя завершить чужую сессию.")
        item["revoked"] = True
        _write_session_registry(registry)
    return {"ok": True}


@app.post("/api/sessions/revoke-all")
def revoke_all_sessions(request: Request, _user=Depends(_require_auth)):
    _require_csrf(request)
    username = _user["username"]
    with _SESSION_LOCK:
        registry = _read_session_registry()
        for item in registry.values():
            if item.get("username", "").casefold() == username.casefold():
                item["revoked"] = True
        _write_session_registry(registry)
    data = store.get()
    if username.casefold() == "admin":
        store.update(admin_session_version=int(data.get("admin_session_version", 0)) + 1)
    else:
        users = data.get("users", [])
        for account in users:
            if str(account.get("username", "")).casefold() == username.casefold():
                account["session_version"] = int(account.get("session_version", 0)) + 1
        store.update(users=users)
    response = JSONResponse({"ok": True, "message": "Все сессии завершены. Войди снова."})
    response.delete_cookie("mcs_session", path="/")
    response.delete_cookie("mcs_csrf", path="/")
    return response




_NET_LAST = {"time": 0.0, "sent": 0, "recv": 0}
_NET_LOCK = threading.Lock()

def _network_rates() -> tuple[float, float]:
    now = time.monotonic()
    counters = psutil.net_io_counters()
    with _NET_LOCK:
        elapsed = now - _NET_LAST["time"]
        if elapsed <= 0 or not _NET_LAST["time"]:
            up = down = 0.0
        else:
            up = max(0, counters.bytes_sent - _NET_LAST["sent"]) / elapsed
            down = max(0, counters.bytes_recv - _NET_LAST["recv"]) / elapsed
        _NET_LAST.update(time=now, sent=counters.bytes_sent, recv=counters.bytes_recv)
    return up, down

def _gpu_info() -> dict[str, Any]:
    # NVIDIA metrics are optional; machines without nvidia-smi report unavailable.
    import subprocess
    try:
        result = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=1.5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode == 0 and result.stdout.strip():
            parts = [x.strip() for x in result.stdout.splitlines()[0].split(",")]
            return {"available": True, "percent": float(parts[0]), "memory_used": float(parts[1]), "memory_total": float(parts[2])}
    except Exception:
        pass
    return {"available": False, "percent": None, "memory_used": None, "memory_total": None}


@app.get("/api/dashboard")
def dashboard(_user=Depends(_require_auth)):
    storage = _storage_info()
    files_total = _count_files()
    files_scanning = files_total is None or _file_count_scanning()
    try:
        cpu = psutil.cpu_percent(interval=None)
        ram = psutil.virtual_memory()
        ram_percent = ram.percent
        ram_used = ram.used
        ram_total = ram.total
    except Exception:
        cpu, ram_percent, ram_used, ram_total = 0, 0, 0, 0
    try:
        net_up, net_down = _network_rates()
    except Exception:
        net_up = net_down = 0.0
    try:
        disk_percent = 100 * storage["used"] / storage["total"] if storage["total"] else 0
    except Exception:
        disk_percent = 0
    try:
        boot_time = float(psutil.boot_time())
        uptime_seconds = max(0.0, time.time() - boot_time)
    except Exception:
        boot_time = 0.0
        uptime_seconds = 0.0
    return {
        "app": APP_NAME,
        "version": APP_VERSION,
        "status": "online",
        "boot_time": boot_time,
        "uptime_seconds": uptime_seconds,
        "files": files_total,
        "files_scanning": files_scanning,
        "storage": storage,
        "cpu": cpu,
        "ram_percent": ram_percent,
        "ram_used": ram_used,
        "ram_total": ram_total,
        "disk_percent": disk_percent,
        "net_up": net_up,
        "net_down": net_down,
        "gpu": _gpu_info(),
        "history": store.recent_transfers(
            actor=None if _user.get("role") == "admin" else _user["username"], limit=8),
    }


@app.get("/api/storage")
def storage(_user=Depends(_require_auth)):
    return _storage_info()


@app.get("/api/storage/health")
def storage_health(_user=Depends(_require_auth)):
    results = []
    smartctl = shutil.which("smartctl")
    for index, root in enumerate(store.roots()):
        try:
            usage = shutil.disk_usage(root)
            mount = root.anchor or str(root)
            status = "ok"
            warnings = []
            if usage.free < 5 * 1024**3:
                status = "warning"
                warnings.append("Осталось меньше 5 ГБ свободного места.")
            elif usage.total and usage.free / usage.total < 0.05:
                status = "warning"
                warnings.append("Свободно меньше 5% объёма.")
            results.append({
                "root": index, "name": root.name or str(root), "path": str(root),
                "exists": root.exists(), "total": usage.total, "used": usage.used,
                "free": usage.free, "status": status, "warnings": warnings,
                "smart_available": bool(smartctl),
                "smart_status": "Доступен smartctl" if smartctl else "SMART не проверен: smartctl не установлен",
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")
            })
        except OSError as exc:
            results.append({"root": index, "name": root.name or str(root), "path": str(root),
                            "exists": False, "status": "error", "warnings": [str(exc)],
                            "smart_available": bool(smartctl), "smart_status": "Диск недоступен"})
    physical_disks = []
    if os.name == "nt":
        try:
            import subprocess
            command = ("Get-PhysicalDisk | Select-Object FriendlyName,HealthStatus,"
                       "OperationalStatus,Size | ConvertTo-Json -Compress")
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                capture_output=True, text=True, timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw = json.loads(proc.stdout)
                if isinstance(raw, dict):
                    raw = [raw]
                for disk in raw if isinstance(raw, list) else []:
                    health = str(disk.get("HealthStatus", "Unknown"))
                    operational = disk.get("OperationalStatus", [])
                    if isinstance(operational, str):
                        operational = [operational]
                    physical_disks.append({
                        "name": str(disk.get("FriendlyName", "Физический диск")),
                        "health": health, "operational": ", ".join(map(str, operational)),
                        "size": int(disk.get("Size") or 0),
                        "status": "ok" if health.casefold() == "healthy" else "warning"
                    })
        except Exception:
            physical_disks = []
    return {"disks": results, "physical_disks": physical_disks,
            "smartctl_installed": bool(smartctl)}




@app.get("/api/files")
def list_files(root: int = 0, path: str = "", _user=Depends(_require_auth)):
    base = _root(root)
    folder = _safe_path(base, path)
    if not folder.exists() or not folder.is_dir():
        raise HTTPException(404, "Папка не найдена.")
    entries = []
    base_resolved = base.resolve()
    with os.scandir(folder) as iterator:
        for item in iterator:
            try:
                if item.name == TRASH_DIRNAME:
                    continue
                # DirEntry caches type/stat checks. Skip symbolic links and Windows
                # reparse points before resolving paths so storage roots cannot be escaped.
                if item.is_symlink():
                    continue
                info = item.stat(follow_symlinks=False)
                if os.name == "nt" and (getattr(info, "st_file_attributes", 0) & 0x400):
                    continue
                child = Path(item.path)
                child.resolve(strict=True).relative_to(base_resolved)
                is_dir = item.is_dir(follow_symlinks=False)
                owner = store.file_owner(child) if not is_dir else None
                entries.append({
                    "name": item.name,
                    "path": (Path(path) / item.name).as_posix().removeprefix("./"),
                    "is_dir": is_dir,
                    "size": 0 if is_dir else info.st_size,
                    "kind": "folder" if is_dir else _file_kind(child),
                    "modified": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                    "uploaded_by": owner.get("display_name") if owner else "—",
                    "uploaded_by_username": owner.get("username") if owner else "",
                })
            except (OSError, ValueError):
                continue
    entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
    return {"root": root, "path": path, "entries": entries}


@app.post("/api/upload")
def upload_file(request: Request, file: UploadFile = File(...), root: int | None = None,
                path: str = "", _user=Depends(_require_auth)):
    _require_csrf(request)
    chosen_root = _pick_root() if root is None else root
    base = _root(chosen_root)
    folder = _safe_path(base, path)
    if not folder.exists() and root is None:
        # In automatic pool mode, mirror the current relative folder on the selected disk.
        folder.mkdir(parents=True, exist_ok=True)
    if not folder.exists() or not folder.is_dir():
        raise HTTPException(404, "Папка назначения не найдена.")
    safe_name = _safe_filename(file.filename or "upload.bin")
    temp = folder / f".mcs-{uuid.uuid4().hex}.uploading"
    count = 0
    try:
        # FastAPI runs sync endpoints in its worker pool. Blocking disk writes
        # therefore do not stall the event loop that serves other phones/users.
        with temp.open("xb") as output:
            while True:
                chunk = file.file.read(4 * 1024 * 1024)
                if not chunk:
                    break
                count += len(chunk)
                if count > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Файл превышает лимит 10 ГиБ.")
                output.write(chunk)
        with _upload_lock:
            destination = _unique_path(folder / safe_name)
            temp.replace(destination)
        actor = _user["username"]
        store.record_file_owner(destination, actor)
        store.add_transfer("Загрузка", destination.name, count, actor=actor,
                           path=(Path(path) / destination.name).as_posix())
        _invalidate_file_count()
        _invalidate_storage_cache()
        return {"ok": True, "name": destination.name, "size": count,
                "root": chosen_root, "path": (Path(path) / destination.name).as_posix().removeprefix("./")}
    except HTTPException:
        try: temp.unlink(missing_ok=True)
        except OSError: pass
        raise
    except OSError as exc:
        try: temp.unlink(missing_ok=True)
        except OSError: pass
        raise HTTPException(500, f"Ошибка сохранения файла: {exc}")
    finally:
        file.file.close()


@lru_cache(maxsize=160)
def _cached_thumbnail(path_text: str, modified_ns: int, file_size: int, kind: str) -> bytes | None:
    from PIL import Image, ImageOps
    target = Path(path_text)
    if kind == "audio":
        source = _audio_cover_bytes(target)
        if not source:
            return None
        return _make_thumbnail(source)
    # Open image files directly: do not read an entire multi-megabyte original
    # into RAM just to create a 112px list thumbnail.
    with Image.open(target) as original:
        image = ImageOps.exif_transpose(original)
        image.thumbnail((112, 112), Image.Resampling.BILINEAR)
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA")
        output = io.BytesIO()
        image.save(output, format="WEBP", quality=76, method=3)
        return output.getvalue()


@app.get("/api/thumbnail")
def file_thumbnail(root: int = 0, path: str = "", _user=Depends(_require_auth)):
    target = _safe_path(_root(root), path, allow_root=False)
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Файл не найден.")

    kind = _file_kind(target)
    if kind not in {"image", "audio"}:
        raise HTTPException(404, "Миниатюра не поддерживается для этого файла.")
    try:
        info = target.stat()
        if kind == "image" and info.st_size > 80 * 1024 * 1024:
            raise HTTPException(413, "Изображение слишком большое для миниатюры.")
        thumbnail = _cached_thumbnail(str(target), int(info.st_mtime_ns), int(info.st_size), kind)
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(500, f"Не удалось прочитать файл миниатюры: {exc}")
    except Exception:
        raise HTTPException(415, "Не удалось создать миниатюру изображения.")
    if not thumbnail:
        raise HTTPException(404, "В файле нет встроенной обложки.")
    return Response(content=thumbnail, media_type="image/webp",
                    headers={"Cache-Control": "private, max-age=120"})


@app.get("/api/preview")
def preview_file(root: int = 0, path: str = "", _user=Depends(_require_auth)):
    target = _safe_path(_root(root), path, allow_root=False)
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Файл не найден.")

    kind = _file_kind(target)
    if kind not in {"image", "audio", "video", "pdf"}:
        raise HTTPException(415, "Предпросмотр этого типа файла не поддерживается.")
    media_type, _encoding = mimetypes.guess_type(target.name)
    allowed_prefixes = ("image/", "audio/", "video/")
    if not media_type or not (media_type.startswith(allowed_prefixes) or media_type == "application/pdf"):
        raise HTTPException(415, "Формат файла не поддерживается для предпросмотра.")
    # SVG is deliberately excluded: it can contain active script when rendered inline.
    if target.suffix.lower() == ".svg":
        raise HTTPException(415, "SVG-файлы открываются только как скачивание.")
    return FileResponse(
        target,
        media_type=media_type,
        filename=target.name,
        content_disposition_type="inline",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
    )


@app.get("/api/download")
def download_file(root: int = 0, path: str = "", _user=Depends(_require_auth)):
    target = _safe_path(_root(root), path, allow_root=False)
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Файл не найден.")
    store.add_transfer("Скачивание", target.name, target.stat().st_size, actor=_user["username"], path=path)
    return FileResponse(target, filename=target.name, media_type="application/octet-stream")


@app.post("/api/delete")
def delete_item(payload: PathRequest, request: Request, _user=Depends(_require_auth)):
    _require_csrf(request)
    target = _safe_path(_root(payload.root), payload.path, allow_root=False)
    if not target.exists():
        raise HTTPException(404, "Объект не найден.")
    if _user.get("role") != "admin":
        if target.is_dir():
            raise HTTPException(403, "Удалять папки может только администратор.")
        owner = store.file_owner(target)
        if not owner or owner.get("username", "").casefold() != _user["username"].casefold():
            raise HTTPException(403, "Обычный пользователь может удалять только собственные загрузки.")
    item = _trash_item(payload.root, payload.path, _user)
    return {"ok": True, "trashed": True, "id": item["id"], "retention_days": TRASH_RETENTION_DAYS}


@app.get("/api/trash")
def list_trash(_user=Depends(_require_auth)):
    _cleanup_trash()
    items = []
    for root_index, root in enumerate(store.roots()):
        for item in _load_trash_index(root):
            items.append({k: item.get(k) for k in (
                "id", "root", "original_path", "name", "is_dir", "size",
                "deleted_at", "deleted_by", "deleted_by_name"
            )})
    items.sort(key=lambda x: x.get("deleted_at", ""), reverse=True)
    return {"items": items, "retention_days": TRASH_RETENTION_DAYS, "count": len(items)}


class TrashActionRequest(BaseModel):
    id: str
    root: int = 0


@app.post("/api/trash/restore")
def restore_trash(payload: TrashActionRequest, request: Request, _user=Depends(_require_auth)):
    _require_csrf(request)
    if payload.root < 0 or payload.root >= len(store.roots()):
        raise HTTPException(400, "Неизвестное хранилище.")
    root = _root(payload.root)
    items = _load_trash_index(root)
    item = next((x for x in items if x.get("id") == payload.id), None)
    if not item:
        raise HTTPException(404, "Объект уже отсутствует в корзине.")
    stored = _trash_dir(root) / str(item.get("stored_name", ""))
    if not stored.exists():
        raise HTTPException(404, "Файл в корзине не найден.")
    original = _safe_path(root, str(item.get("original_path", "")), allow_root=False)
    parent = original.parent
    if not parent.exists() or not parent.is_dir():
        raise HTTPException(409, "Исходная папка больше не существует. Создай её и повтори восстановление.")
    destination = _unique_path(original)
    try:
        shutil.move(str(stored), str(destination))
    except OSError as exc:
        raise HTTPException(500, f"Не удалось восстановить объект: {exc}")
    items = [x for x in items if x.get("id") != payload.id]
    _save_trash_index(root, items)
    if destination.is_file() and item.get("original_owner"):
        store.record_file_owner(destination, str(item["original_owner"]))
    store.add_transfer("Восстановление из корзины", destination.name,
                       int(item.get("size", 0)), actor=_user["username"],
                       path=str(item.get("original_path", "")))
    _invalidate_file_count()
    _invalidate_storage_cache()
    return {"ok": True, "name": destination.name, "restored_path": str(destination.relative_to(root)).replace("\\", "/")}


@app.post("/api/trash/delete")
def permanently_delete_trash(payload: TrashActionRequest, request: Request, _user=Depends(_require_admin)):
    _require_csrf(request)
    if payload.root < 0 or payload.root >= len(store.roots()):
        raise HTTPException(400, "Неизвестное хранилище.")
    root = _root(payload.root)
    items = _load_trash_index(root)
    item = next((x for x in items if x.get("id") == payload.id), None)
    if not item:
        raise HTTPException(404, "Объект уже отсутствует в корзине.")
    stored = _trash_dir(root) / str(item.get("stored_name", ""))
    try:
        if stored.is_dir():
            shutil.rmtree(stored)
        else:
            stored.unlink(missing_ok=True)
    except OSError as exc:
        raise HTTPException(500, f"Не удалось окончательно удалить объект: {exc}")
    _save_trash_index(root, [x for x in items if x.get("id") != payload.id])
    _invalidate_storage_cache()
    return {"ok": True}


@app.post("/api/trash/empty")
def empty_trash(request: Request, _user=Depends(_require_admin)):
    _require_csrf(request)
    deleted = 0
    for root in store.roots():
        folder = _trash_dir(root)
        if folder.exists():
            for child in folder.iterdir():
                if child.name == "index.json":
                    continue
                try:
                    shutil.rmtree(child) if child.is_dir() else child.unlink(missing_ok=True)
                    deleted += 1
                except OSError:
                    pass
            _save_trash_index(root, [])
    _invalidate_storage_cache()
    return {"ok": True, "deleted": deleted}


@app.post("/api/folder")
def create_folder(payload: FolderRequest, request: Request, _user=Depends(_require_auth)):
    _require_csrf(request)
    name = _safe_filename(payload.name)
    if name != payload.name.strip() or name in {".", ".."}:
        raise HTTPException(400, "Недопустимое имя папки.")
    base = _root(payload.root)
    parent = _safe_path(base, payload.path)
    if not parent.exists() or not parent.is_dir():
        raise HTTPException(404, "Родительская папка не найдена.")
    target = _safe_path(base, (Path(payload.path) / name).as_posix(), allow_root=False)
    try:
        target.mkdir()
        _invalidate_storage_cache()
    except FileExistsError:
        raise HTTPException(409, "Такая папка уже существует.")
    except OSError as exc:
        raise HTTPException(500, f"Не удалось создать папку: {exc}")
    store.add_transfer("Создание папки", name, 0, actor=_user["username"], path=(Path(payload.path) / name).as_posix())
    return {"ok": True}


@app.get("/api/settings")
def get_settings(_user=Depends(_require_auth)):
    return store.get_appearance()


@app.post("/api/settings/appearance")
def set_appearance(payload: AppearanceRequest, request: Request, _user=Depends(_require_admin)):
    _require_csrf(request)
    appearance = store.update_appearance({
        "accent": payload.accent.upper(),
        "density": payload.density,
        "font_size": payload.font_size,
        "radius": payload.radius,
        "file_view": payload.file_view,
        "style_mode": payload.style_mode,
        "text_color": payload.text_color.upper(),
        "subtext_color": payload.subtext_color.upper(),
        "button_color": payload.button_color.upper(),
    })
    return {"ok": True, **appearance}


@app.post("/api/settings/accent")
def set_accent(payload: AccentRequest, request: Request, _user=Depends(_require_admin)):
    _require_csrf(request)
    appearance = store.update_appearance({"accent": payload.accent.upper()})
    return {"ok": True, "accent": appearance["accent"]}


@app.post("/api/settings/password")
def change_password(payload: ChangePassword, request: Request, _user=Depends(_require_auth)):
    _require_csrf(request)
    username = _user["username"]
    if not store.verify_account_password(username, payload.current_password):
        raise HTTPException(401, "Текущий пароль указан неверно.")
    store.update_account_password(username, payload.new_password)
    response = JSONResponse({"ok": True, "message": "Пароль изменён. Выполнен повторный вход."})
    _make_session(request, response, username)
    store.record_activity("Смена пароля", "Пароль аккаунта изменён", 0, actor=username)
    return response


@app.get("/api/account/profile")
async def account_profile(_user=Depends(_require_auth)):
    return {k: _user.get(k) for k in ("username", "display_name", "role")}


@app.get("/api/users")
async def list_users(_admin=Depends(_require_admin)):
    return {"users": store.list_accounts()}


@app.post("/api/users")
def create_user(payload: CreateAccountRequest, request: Request, _admin=Depends(_require_admin)):
    _require_csrf(request)
    try:
        account = store.create_account(payload.username, payload.password, payload.display_name, payload.role)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    store.record_activity("Создание аккаунта", account["username"], 0, actor=_admin["username"],
                          details=f"Роль: {account['role']}")
    return {"ok": True, "user": account}


@app.post("/api/users/{username}/active")
def set_user_active(username: str, payload: AccountActiveRequest, request: Request,
                          _admin=Depends(_require_admin)):
    _require_csrf(request)
    if username.casefold() == _admin["username"].casefold():
        raise HTTPException(400, "Нельзя отключить собственный аккаунт администратора.")
    ok = store.set_account_active(username, payload.active)
    if not ok:
        raise HTTPException(404, "Аккаунт не найден или его нельзя изменить.")
    store.record_activity("Активация аккаунта" if payload.active else "Отключение аккаунта",
                          username, 0, actor=_admin["username"])
    return {"ok": True}


@app.get("/api/activity")
def get_activity(limit: int = 250, _user=Depends(_require_auth)):
    actor = None if _user.get("role") == "admin" else _user["username"]
    return {"entries": store.activity(actor=actor, limit=limit), "scope": "all" if actor is None else "self"}


# ---- Local runtime ----------------------------------------------------------

class CloudServerRuntime:
    """Starts the local web server and records useful diagnostics for Windows builds."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._server: uvicorn.Server | None = None
        self._lock = threading.RLock()
        self.last_error = ""
        self._external_server = False
        self.log_path = store.directory / "logs" / "server.log"
        self._configure_logging()

    def _configure_logging(self) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            logger = logging.getLogger("mycloud.server")
            logger.setLevel(logging.INFO)
            handler = next(
                (h for h in logger.handlers if getattr(h, "baseFilename", None) == str(self.log_path)),
                None,
            )
            if handler is None:
                handler = logging.handlers.RotatingFileHandler(
                    self.log_path, maxBytes=1_500_000, backupCount=3, encoding="utf-8"
                )
                handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
                logger.addHandler(handler)
            # Keep Uvicorn startup errors in the same log. This is especially important
            # for --windowed PyInstaller builds, where there is no visible console.
            uvicorn_logger = logging.getLogger("uvicorn.error")
            uvicorn_logger.setLevel(logging.INFO)
            if not any(getattr(h, "baseFilename", None) == str(self.log_path) for h in uvicorn_logger.handlers):
                uvicorn_logger.addHandler(handler)
        except OSError:
            # Logging must never prevent the cloud server from starting.
            pass

    def _log(self, message: str, *, error: bool = False) -> None:
        try:
            logging.getLogger("mycloud.server").log(logging.ERROR if error else logging.INFO, message)
        except Exception:
            pass

    def _probe_existing_server(self) -> bool:
        """Avoid false OFFLINE when the same cloud is already running in another process."""
        try:
            with urlopen(f"http://127.0.0.1:{PORT}/api/ping", timeout=1.5) as response:
                payload = json.loads(response.read(4096).decode("utf-8", errors="replace"))
            return payload.get("status") == "online" and payload.get("app") == APP_NAME
        except Exception:
            return False

    def _port_is_busy(self) -> bool:
        try:
            with socket.create_connection((HOST, PORT), timeout=0.35):
                return True
        except OSError:
            return False

    @property
    def running(self) -> bool:
        if self._external_server:
            if self._probe_existing_server():
                return True
            self._external_server = False
        return bool(self._server and self._server.started and self._thread and self._thread.is_alive())

    def start(self) -> tuple[bool, str]:
        with self._lock:
            if self.running:
                return True, f"http://127.0.0.1:{PORT}/"

            # If a previous manager or EXE instance owns the port, reuse it only
            # when its health endpoint identifies My Cloud Server.
            if self._probe_existing_server():
                self._external_server = True
                self._log("Подключились к уже работающему экземпляру My Cloud Server.")
                return True, f"http://127.0.0.1:{PORT}/"

            if self._port_is_busy():
                self.last_error = (
                    f"Порт {PORT} уже занят другой программой.\n"
                    "Закрой прежний экземпляр My Cloud Server или приложение, использующее этот порт, "
                    "затем запусти программу снова.\n\n"
                    f"Журнал диагностики: {self.log_path}"
                )
                self._log(self.last_error, error=True)
                return False, self.last_error

            self._external_server = False
            self.last_error = ""
            self._log(f"Запуск веб-сервера на {HOST}:{PORT}.")
            try:
                # Explicit asyncio + h11 avoids dynamic auto-discovery of optional
                # protocols in frozen PyInstaller executables.
                config = uvicorn.Config(
                    app, host=HOST, port=PORT, log_level="info", access_log=False,
                    server_header=False, date_header=False, loop="asyncio", http="h11",
                    ws="none", lifespan="on", log_config=None,
                )
                server = uvicorn.Server(config)
            except Exception as exc:
                self.last_error = f"Не удалось подготовить веб-сервер: {type(exc).__name__}: {exc}"
                self._log(self.last_error + "\n" + traceback.format_exc(), error=True)
                return False, self.last_error + f"\nЖурнал: {self.log_path}"

            def run_server() -> None:
                try:
                    server.run()
                    if not server.started and not server.should_exit:
                        self.last_error = "Uvicorn завершился до запуска HTTP-сервера. Проверь журнал диагностики."
                        self._log(self.last_error, error=True)
                except BaseException as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._log("Ошибка фонового веб-сервера: " + self.last_error + "\n" + traceback.format_exc(), error=True)

            thread = threading.Thread(target=run_server, name="MyCloudWebServer", daemon=True)
            self._server = server
            self._thread = thread
            thread.start()

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if server.started and thread.is_alive():
                self._log("Веб-сервер успешно запущен.")
                return True, f"http://127.0.0.1:{PORT}/"
            if not thread.is_alive():
                details = self.last_error or "Поток сервера завершился без подробностей."
                self.last_error = (
                    "Веб-сервер не запустился.\n" + details +
                    f"\n\nЖурнал диагностики: {self.log_path}"
                )
                return False, self.last_error
            time.sleep(0.1)

        details = self.last_error or "Сервер не подтвердил запуск за 10 секунд."
        self.last_error = (
            details + f"\n\nПроверь, не блокирует ли запуск защитная программа.\nЖурнал: {self.log_path}"
        )
        self._log(self.last_error, error=True)
        return False, self.last_error

    def stop(self) -> None:
        with self._lock:
            if self._external_server:
                # This window attached to another manager instance; it must not
                # shut down the server owned by that other process.
                self._external_server = False
                return
            server, thread = self._server, self._thread
            self._server = None
            self._thread = None
            if server:
                server.should_exit = True
        if thread and thread.is_alive():
            thread.join(timeout=8)
        self._log("Остановка веб-сервера завершена.")


runtime = CloudServerRuntime()
