from __future__ import annotations

import json
import os
import re
import threading
import secrets
from pathlib import Path
from typing import Any

APP_NAME = "MyCloudServer"
DEFAULT_ACCENT = "#8B5CF6"
DEFAULT_APPEARANCE = {
    "accent": DEFAULT_ACCENT,
    "secondary_color": "#477EEB",
    "text_color": "#F4F4F5",
    "subtext_color": "#9999A4",
    "button_color": DEFAULT_ACCENT,
    "style_mode": "glass",
    "density": "comfortable",
    "font_size": "normal",
    "radius": "soft",
    "file_view": "list",
}

def normalize_appearance(values: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a complete, validated appearance profile, including legacy configs."""
    appearance = dict(DEFAULT_APPEARANCE)
    if isinstance(values, dict):
        appearance.update(values)

    for key in ("accent", "secondary_color", "text_color", "subtext_color", "button_color"):
        value = appearance.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            value = DEFAULT_APPEARANCE[key]
        appearance[key] = value.upper()

    # Legacy values are normalized for older config files but no longer exposed in the UI.
    allowed = {
        "style_mode": {"glass", "classic", "minimal"},
        "density": {"compact", "comfortable", "spacious"},
        "font_size": {"small", "normal", "large"},
        "radius": {"sharp", "soft", "round"},
        "file_view": {"list", "cards"},
    }
    for key, values_allowed in allowed.items():
        if appearance.get(key) not in values_allowed:
            appearance[key] = DEFAULT_APPEARANCE[key]

    appearance.pop("ui_scale", None)
    appearance.pop("background", None)
    return appearance


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA")
    root = Path(base) / APP_NAME if base else Path.home() / ".mycloudserver"
    root.mkdir(parents=True, exist_ok=True)
    return root


class ConfigStore:
    """Small JSON config store. Password hashes and random signing key stay in APPDATA."""

    def __init__(self) -> None:
        self.directory = app_data_dir()
        self.path = self.directory / "config.json"
        self.lock = threading.RLock()
        self._data = self._load()

    def _load(self) -> dict[str, Any]:
        default_root = Path.home() / "Documents" / "MyCloudServerStorage"
        default_root.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError, json.JSONDecodeError):
            data = {}

        roots: list[str] = []
        raw_roots = data.get("storage_roots", [str(default_root)])
        if isinstance(raw_roots, list):
            for raw in raw_roots:
                try:
                    p = Path(str(raw)).expanduser()
                    p.mkdir(parents=True, exist_ok=True)
                    resolved = str(p.resolve())
                    if resolved not in roots:
                        roots.append(resolved)
                except (OSError, ValueError):
                    continue
        if not roots:
            roots = [str(default_root.resolve())]

        raw_appearance = data.get("appearance", {})
        if not isinstance(raw_appearance, dict):
            raw_appearance = {}
        appearance = normalize_appearance({
            **raw_appearance,
            "accent": raw_appearance.get("accent", data.get("accent", DEFAULT_ACCENT)),
        })

        raw_history = data.get("transfer_history", [])
        if not isinstance(raw_history, list):
            raw_history = []
        raw_history = [{**entry,
                        "actor": entry.get("actor", "admin"),
                        "display_name": entry.get("display_name", "Администратор"),
                        "role": entry.get("role", "admin")}
                       for entry in raw_history if isinstance(entry, dict)]
        raw_activity = data.get("activity_log", [])
        if not isinstance(raw_activity, list):
            raw_activity = []
        if not raw_activity and raw_history:
            # Preserve the old single-admin history when upgrading from 0.2.x.
            raw_activity = [{**entry,
                             "actor": entry.get("actor", "admin"),
                             "display_name": entry.get("display_name", "Администратор"),
                             "role": entry.get("role", "admin"),
                             "details": entry.get("details", "История до обновления")}
                            for entry in raw_history if isinstance(entry, dict)]

        return {
            "storage_roots": roots,
            "accent": appearance["accent"],
            "appearance": appearance,
            "admin_salt": data.get("admin_salt", ""),
            "admin_hash": data.get("admin_hash", ""),
            "admin_created_at": data.get("admin_created_at", ""),
            "signing_key": data.get("signing_key") or secrets.token_hex(32),
            "transfer_history": raw_history[-500:],
            "users": data.get("users", []) if isinstance(data.get("users", []), list) else [],
            "activity_log": raw_activity[-1000:],
            "file_owners": data.get("file_owners", {}) if isinstance(data.get("file_owners", {}), dict) else {},
            "admin_session_version": int(data.get("admin_session_version", 0) or 0),
        }

    def save(self) -> None:
        with self.lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(self.path)

    def get(self) -> dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self._data))

    def update(self, **values: Any) -> None:
        with self.lock:
            self._data.update(values)
            if "accent" in values:
                appearance = dict(self._data.get("appearance", DEFAULT_APPEARANCE))
                appearance["accent"] = str(values["accent"]).upper()
                self._data["appearance"] = appearance
            if "appearance" in values and isinstance(values["appearance"], dict):
                appearance = normalize_appearance(values["appearance"])
                self._data["appearance"] = appearance
                self._data["accent"] = appearance["accent"]
            self.save()

    def update_appearance(self, values: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            appearance = dict(self._data.get("appearance", {}))
            appearance.update(values)
            appearance = normalize_appearance(appearance)
            self._data["appearance"] = appearance
            self._data["accent"] = appearance["accent"]
            self.save()
            return dict(appearance)

    def roots(self) -> list[Path]:
        # Avoid serializing/deep-copying the complete config (which may contain
        # hundreds of file-owner records) just to read the small root list.
        with self.lock:
            return [Path(p) for p in self._data.get("storage_roots", [])]

    def get_appearance(self) -> dict[str, Any]:
        with self.lock:
            return normalize_appearance(self._data.get("appearance", {}))

    def get_accent(self) -> str:
        with self.lock:
            return str(self._data.get("accent", DEFAULT_ACCENT))

    def get_signing_key(self) -> str:
        with self.lock:
            return str(self._data.get("signing_key", ""))

    def recent_transfers(self, actor: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
        key = self._username_key(actor) if actor else None
        with self.lock:
            history = self._data.get("transfer_history", [])
            if key:
                selected = [entry for entry in history
                            if self._username_key(entry.get("actor", "admin")) == key]
            else:
                selected = list(history)
            return [dict(entry) for entry in selected[:max(1, min(int(limit), 100))]]

    def add_root(self, value: str | Path) -> tuple[bool, str]:
        try:
            new_root = Path(value).expanduser()
            new_root.mkdir(parents=True, exist_ok=True)
            new_root = new_root.resolve()
        except OSError as exc:
            return False, f"Не удалось создать или открыть папку: {exc}"

        with self.lock:
            existing = [Path(p).resolve() for p in self._data["storage_roots"]]
            for old in existing:
                if new_root == old or new_root in old.parents or old in new_root.parents:
                    return False, "Папки хранилища не должны совпадать или находиться одна внутри другой."
            self._data["storage_roots"].append(str(new_root))
            self.save()
        return True, str(new_root)

    def remove_root(self, index: int) -> tuple[bool, str]:
        with self.lock:
            roots = self._data["storage_roots"]
            if len(roots) <= 1:
                return False, "Нельзя удалить последнее хранилище."
            if index < 0 or index >= len(roots):
                return False, "Неверный номер хранилища."
            removed = roots.pop(index)
            self.save()
        # Removing a root from the pool never deletes its files.
        return True, removed

    def admin_configured(self) -> bool:
        with self.lock:
            return bool(self._data.get("admin_salt") and self._data.get("admin_hash"))

    def set_credentials(self, salt_hex: str, hash_hex: str) -> None:
        # Rotating the signing key invalidates every old session after an admin password reset.
        with self.lock:
            self._data["admin_salt"] = salt_hex
            self._data["admin_hash"] = hash_hex
            self._data["signing_key"] = secrets.token_hex(32)
            self._data["admin_session_version"] = int(self._data.get("admin_session_version", 0)) + 1
            self.save()

    def verify_password(self, password: str) -> bool:
        import hashlib
        import hmac

        with self.lock:
            salt_hex = self._data.get("admin_salt", "")
            hash_hex = self._data.get("admin_hash", "")
        if not salt_hex or not hash_hex:
            return False
        try:
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(hash_hex)
            actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
            return hmac.compare_digest(actual, expected)
        except (ValueError, TypeError):
            return False

    @staticmethod
    def _hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
        import hashlib
        salt = salt or secrets.token_bytes(16)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
        return salt.hex(), digest.hex()

    @staticmethod
    def _verify_hash(password: str, salt_hex: str, hash_hex: str) -> bool:
        import hashlib
        import hmac
        try:
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(hash_hex)
            actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
            return hmac.compare_digest(actual, expected)
        except (ValueError, TypeError):
            return False

    def set_password(self, password: str) -> None:
        if len(password) < 6:
            raise ValueError("Пароль должен содержать не менее 6 символов.")
        salt_hex, hash_hex = self._hash_password(password)
        self.set_credentials(salt_hex, hash_hex)

    @staticmethod
    def _username_key(username: str) -> str:
        return str(username or "").strip().casefold()

    def get_account(self, username: str) -> dict[str, Any] | None:
        key = self._username_key(username)
        with self.lock:
            if key == "admin" and self._data.get("admin_salt") and self._data.get("admin_hash"):
                return {"username": "admin", "display_name": "Администратор", "role": "admin",
                        "active": True, "session_version": int(self._data.get("admin_session_version", 0)),
                        "created_at": self._data.get("admin_created_at", "")}
            for account in self._data.get("users", []):
                if self._username_key(account.get("username", "")) == key:
                    return dict(account)
        return None

    def list_accounts(self) -> list[dict[str, Any]]:
        with self.lock:
            accounts: list[dict[str, Any]] = []
            if self._data.get("admin_salt") and self._data.get("admin_hash"):
                accounts.append({"username": "admin", "display_name": "Администратор", "role": "admin",
                                 "active": True, "created_at": self._data.get("admin_created_at", "")})
            accounts.extend(dict(account) for account in self._data.get("users", []))
        accounts.sort(key=lambda item: (0 if item.get("role") == "admin" else 1,
                                        str(item.get("username", "")).casefold()))
        keys = ("username", "display_name", "role", "active", "created_at")
        return [{key: account.get(key) for key in keys} for account in accounts]

    def verify_account_password(self, username: str, password: str) -> bool:
        key = self._username_key(username)
        if key == "admin":
            return self.verify_password(password)
        account = self.get_account(key)
        if not account or not account.get("active", True):
            return False
        return self._verify_hash(password, str(account.get("salt", "")), str(account.get("password_hash", "")))

    def create_account(self, username: str, password: str, display_name: str = "", role: str = "user") -> dict[str, Any]:
        import re
        key = self._username_key(username)
        if not re.fullmatch(r"[a-zA-Z0-9._-]{3,32}", key):
            raise ValueError("Логин: от 3 до 32 символов, только латиница, цифры, точка, дефис и подчёркивание.")
        if key == "admin" or self.get_account(key):
            raise ValueError("Такой логин уже существует.")
        if len(password) < 6:
            raise ValueError("Пароль должен содержать не менее 6 символов.")
        if role not in {"user", "admin"}:
            role = "user"
        salt_hex, hash_hex = self._hash_password(password)
        from datetime import datetime, timezone
        account = {
            "username": key,
            "display_name": (display_name or key).strip()[:48] or key,
            "role": role,
            "active": True,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "salt": salt_hex,
            "password_hash": hash_hex,
            "session_version": 0,
        }
        with self.lock:
            users = self._data.setdefault("users", [])
            if any(self._username_key(x.get("username", "")) == key for x in users):
                raise ValueError("Такой логин уже существует.")
            users.append(account)
            self.save()
        return {k: account.get(k) for k in ("username", "display_name", "role", "active", "created_at")}

    def set_account_active(self, username: str, active: bool) -> bool:
        key = self._username_key(username)
        if key == "admin":
            return False
        with self.lock:
            for account in self._data.get("users", []):
                if self._username_key(account.get("username", "")) == key:
                    account["active"] = bool(active)
                    account["session_version"] = int(account.get("session_version", 0)) + 1
                    self.save()
                    return True
        return False

    def update_account_password(self, username: str, password: str) -> bool:
        if len(password) < 6:
            raise ValueError("Пароль должен содержать не менее 6 символов.")
        key = self._username_key(username)
        if key == "admin":
            self.set_password(password)
            return True
        salt_hex, hash_hex = self._hash_password(password)
        with self.lock:
            for account in self._data.get("users", []):
                if self._username_key(account.get("username", "")) == key:
                    account["salt"] = salt_hex
                    account["password_hash"] = hash_hex
                    account["session_version"] = int(account.get("session_version", 0)) + 1
                    self.save()
                    return True
        return False

    def record_activity(self, action: str, name: str, size: int = 0, status: str = "OK",
                        actor: str = "admin", details: str = "", path: str = "") -> None:
        from datetime import datetime, timezone
        actor_account = self.get_account(actor) or {"username": actor, "display_name": actor, "role": "unknown"}
        entry = {
            "id": secrets.token_hex(8),
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "action": str(action)[:80],
            "name": str(name)[:240],
            "size": max(0, int(size)),
            "status": str(status)[:24],
            "actor": str(actor_account.get("username", actor))[:32],
            "display_name": str(actor_account.get("display_name", actor))[:48],
            "role": str(actor_account.get("role", "user"))[:16],
            "details": str(details)[:240],
            "path": str(path)[:500],
        }
        with self.lock:
            activity = self._data.setdefault("activity_log", [])
            activity.insert(0, entry)
            self._data["activity_log"] = activity[:1000]
            history = self._data.setdefault("transfer_history", [])
            history.insert(0, entry)
            self._data["transfer_history"] = history[:500]
            self.save()

    def add_transfer(self, action: str, name: str, size: int, status: str = "OK", actor: str = "admin", path: str = "") -> None:
        self.record_activity(action, name, size, status, actor=actor, path=path)

    def record_file_owner(self, path: str | Path, actor: str) -> None:
        from datetime import datetime, timezone
        account = self.get_account(actor) or {"username": actor, "display_name": actor}
        key = str(Path(path).resolve()).casefold()
        with self.lock:
            owners = self._data.setdefault("file_owners", {})
            owners[key] = {"username": account.get("username", actor),
                           "display_name": account.get("display_name", actor),
                           "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            self.save()

    def file_owner(self, path: str | Path) -> dict[str, Any] | None:
        key = str(Path(path).resolve()).casefold()
        # File listings call this once per row. Copy only one small record instead
        # of cloning the full config and all ownership/activity metadata each time.
        with self.lock:
            owner = self._data.get("file_owners", {}).get(key)
            return dict(owner) if isinstance(owner, dict) else None

    def remove_file_owner(self, path: str | Path) -> None:
        key = str(Path(path).resolve()).casefold()
        with self.lock:
            self._data.setdefault("file_owners", {}).pop(key, None)
            self.save()

    def activity(self, actor: str | None = None, limit: int = 250) -> list[dict[str, Any]]:
        actor_key = self._username_key(actor) if actor else None
        maximum = max(1, min(int(limit), 500))
        with self.lock:
            entries = self._data.get("activity_log", [])
            if actor_key:
                selected = [item for item in entries
                            if self._username_key(item.get("actor", "")) == actor_key]
            else:
                selected = entries[:maximum]
            return [dict(item) for item in selected[:maximum]]


store = ConfigStore()
