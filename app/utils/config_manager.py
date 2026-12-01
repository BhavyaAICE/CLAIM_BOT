"""
Config Manager — thread-safe multi-account config storage using JSON.
Security & reliability features:
  - Encrypts Discord tokens at rest (device/app-bound PBKDF2 + HMAC-authenticated cipher)
  - Atomic writes via temp file + os.replace() to prevent corruption on crash
  - Restrictive 0600 file permissions where supported by the OS
  - Preserves a .bak copy if config.json is ever corrupted
  - Validates token format, Discord snowflakes, and webhook URLs
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import uuid
from pathlib import Path

# On Android, use app private storage; on desktop, use app directory
try:
    from android.storage import app_storage_path  # type: ignore
    CONFIG_DIR = Path(app_storage_path())
except ImportError:
    CONFIG_DIR = Path(__file__).parent.parent

CONFIG_PATH = CONFIG_DIR / "config.json"
KEY_PATH = CONFIG_DIR / ".device.key"

_lock = threading.Lock()
_config: dict = {}
_last_loaded_mtime_ns: int = -1

_WEBHOOK_RE = re.compile(
    r"^https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/webhooks/\d{17,22}/[A-Za-z0-9_\-]{20,}$"
)


def _restrict_permissions(path: Path):
    try:
        if os.name == "posix":
            os.chmod(path, 0o600)
    except OSError:
        pass


def _get_or_create_master_key() -> bytes:
    """Return a 32-byte app-local secret key persisted with 0600 permissions."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if KEY_PATH.exists():
        try:
            raw = KEY_PATH.read_bytes()
            if len(raw) >= 32:
                return raw[:32]
        except OSError:
            pass
    key = secrets.token_bytes(32)
    try:
        # Exclusive atomic create prevents multi-process race between UI and service
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(str(KEY_PATH), flags, 0o600)
        try:
            os.write(fd, key)
        finally:
            os.close(fd)
        _restrict_permissions(KEY_PATH)
        return key
    except FileExistsError:
        try:
            raw = KEY_PATH.read_bytes()
            if len(raw) >= 32:
                return raw[:32]
        except OSError:
            pass
    tmp = KEY_PATH.with_suffix(".tmp")
    tmp.write_bytes(key)
    _restrict_permissions(tmp)
    os.replace(tmp, KEY_PATH)
    _restrict_permissions(KEY_PATH)
    return key


def _derive_keys(salt: bytes, include_node: bool = False) -> tuple[bytes, bytes]:
    master = _get_or_create_master_key()
    secret_material = master + (str(uuid.getnode()).encode("utf-8") if include_node else b"")
    material = hashlib.pbkdf2_hmac("sha256", secret_material, salt, 10_000, dklen=64)
    return material[:32], material[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a secret string into 'enc:v1:<b64(salt+nonce+mac+ciphertext)>'."""
    if not plaintext:
        return ""
    if plaintext.startswith("enc:v1:"):
        return plaintext
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(salt, include_node=False)
    data = plaintext.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(data))
    ct = bytes(a ^ b for a, b in zip(data, stream))
    mac = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
    blob = base64.urlsafe_b64encode(salt + nonce + mac + ct).decode("ascii")
    return f"enc:v1:{blob}"


def decrypt_secret(value: str) -> str:
    """Decrypt an 'enc:v1:...' secret or return legacy plaintext as-is."""
    if not value:
        return ""
    if not value.startswith("enc:v1:"):
        return value
    try:
        raw = base64.urlsafe_b64decode(value[7:].encode("ascii"))
        if len(raw) < 64:
            return ""
        salt, nonce, mac, ct = raw[:16], raw[16:32], raw[32:64], raw[64:]
        for include_node in (False, True):
            enc_key, mac_key = _derive_keys(salt, include_node=include_node)
            expected_mac = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
            if hmac.compare_digest(mac, expected_mac):
                stream = _keystream(enc_key, nonce, len(ct))
                return bytes(a ^ b for a, b in zip(ct, stream)).decode("utf-8")
        return ""
    except Exception:
        return ""


# ── Validators ───────────────────────────────────────────────────────────────

def is_valid_discord_token(token: str) -> bool:
    t = token.strip()
    if len(t) < 50 or any(ch.isspace() for ch in t):
        return False
    parts = t.split(".")
    if len(parts) != 3 or any(not p for p in parts):
        return False
    return bool(_extract_user_id(t))


def is_valid_snowflake(value: str) -> bool:
    v = value.strip()
    return v.isdigit() and 17 <= len(v) <= 22


def is_valid_discord_webhook(url: str) -> bool:
    return bool(_WEBHOOK_RE.match(url.strip()))


def _default_config() -> dict:
    return {
        "accounts": {},
        "claim_keywords": ["claim"],
        "auto_claim_delay": 0.3,
        "monitoring_active": False,
        "notifications": {
            "push_enabled": True,
            "sound_enabled": True,
            "discord_dm_user_id": "",
            "discord_webhook_url": "",
        },
    }


def _default_account(account_id: str, token_enc: str, user_id: str = "", username: str = "") -> dict:
    return {
        "id": account_id,
        "token_enc": token_enc,
        "user_id": user_id,
        "username": username,
        "servers": {},
    }


def _default_server(guild_id: str, name: str = "") -> dict:
    return {
        "guild_id": guild_id,
        "name": name,
        "enabled": False,
        "prefixes": [],
        "tracked_users": [],
        "tracked_roles": [],
        "min_amount": 0.0,
        "max_amount": 0.0,
        "claim_mode": "button",
        "claim_command": ",c",
        "notification_channel_id": 0,
    }


def _extract_user_id(token: str) -> str:
    """Decode Discord user ID from the base64 prefix of a user token."""
    try:
        first = token.strip().split(".")[0]
        padded = first + "=" * (-len(first) % 4)
        decoded = base64.b64decode(padded).decode("utf-8")
        if decoded.isdigit():
            return decoded
    except Exception:
        pass
    return ""


def derive_account_id(token: str) -> str:
    uid = _extract_user_id(token)
    if uid:
        return uid
    return hashlib.sha1(token.strip().encode("utf-8")).hexdigest()[:12]


def _migrate_and_encrypt_unlocked() -> bool:
    """Migrate legacy single-token config and encrypt any plaintext tokens."""
    changed = False
    if "accounts" not in _config or not isinstance(_config["accounts"], dict):
        _config["accounts"] = {}
        changed = True

    old_token = (_config.pop("token", "") or "").strip()
    old_servers = _config.pop("servers", None)

    if old_token and not _config["accounts"]:
        acc_id = derive_account_id(old_token)
        uid = _extract_user_id(old_token)
        acc = _default_account(acc_id, encrypt_secret(old_token), user_id=uid)
        if isinstance(old_servers, dict):
            acc["servers"] = old_servers
        _config["accounts"][acc_id] = acc
        changed = True
    elif old_servers is not None:
        changed = True

    for acc in _config["accounts"].values():
        plain = acc.pop("token", "")
        if plain and not acc.get("token_enc"):
            acc["token_enc"] = encrypt_secret(plain)
            changed = True
        elif acc.get("token_enc") and not str(acc["token_enc"]).startswith("enc:v1:"):
            acc["token_enc"] = encrypt_secret(acc["token_enc"])
            changed = True

    return changed


def load() -> dict:
    global _config, _last_loaded_mtime_ns
    with _lock:
        if CONFIG_PATH.exists():
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    _config = json.load(f)
                if not isinstance(_config, dict):
                    raise ValueError("Invalid root config type")
            except (json.JSONDecodeError, ValueError, OSError):
                # Preserve corrupted file for recovery before resetting
                try:
                    shutil.copy2(CONFIG_PATH, CONFIG_PATH.with_suffix(".json.bak"))
                except OSError:
                    pass
                _config = _default_config()
                _save_unlocked()
        else:
            _config = _default_config()
            _save_unlocked()

        if _migrate_and_encrypt_unlocked():
            _save_unlocked()
        try:
            _last_loaded_mtime_ns = CONFIG_PATH.stat().st_mtime_ns
        except OSError:
            _last_loaded_mtime_ns = -1
    return _config


def load_if_changed() -> dict:
    """Reload config.json only when its file modification timestamp changed."""
    try:
        mtime = CONFIG_PATH.stat().st_mtime_ns
    except OSError:
        mtime = -1
    if mtime != _last_loaded_mtime_ns or not _config:
        return load()
    return _config


def _save_unlocked():
    global _last_loaded_mtime_ns
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(_config, f, indent=4)
    _restrict_permissions(tmp_path)
    os.replace(tmp_path, CONFIG_PATH)
    _restrict_permissions(CONFIG_PATH)
    try:
        _last_loaded_mtime_ns = CONFIG_PATH.stat().st_mtime_ns
    except OSError:
        pass


def save():
    with _lock:
        _save_unlocked()


def get() -> dict:
    with _lock:
        return json.loads(json.dumps(_config))


def get_claim_keywords() -> list:
    with _lock:
        return list(_config.get("claim_keywords", ["claim"]))


def set_claim_keywords(keywords: list[str]):
    cleaned = [k.strip().lower()[:40] for k in keywords if k.strip()]
    with _lock:
        _config["claim_keywords"] = cleaned or ["claim"]
        _save_unlocked()


def get_monitoring_active() -> bool:
    with _lock:
        return bool(_config.get("monitoring_active", False))


def set_monitoring_active(active: bool):
    val = bool(active)
    with _lock:
        if _config.get("monitoring_active") is not val:
            _config["monitoring_active"] = val
            _save_unlocked()


def get_delay() -> float:
    with _lock:
        try:
            return max(0.05, min(10.0, float(_config.get("auto_claim_delay", 0.3))))
        except (TypeError, ValueError):
            return 0.3


def get_notification_settings() -> dict:
    with _lock:
        defaults = {
            "push_enabled": True,
            "sound_enabled": True,
            "discord_dm_user_id": "",
            "discord_webhook_url": "",
        }
        saved = _config.get("notifications", {})
        if isinstance(saved, dict):
            defaults.update(saved)
        return defaults


def update_notification_settings(
    push_enabled: bool = None,
    sound_enabled: bool = None,
    discord_dm_user_id: str = None,
    discord_webhook_url: str = None,
):
    with _lock:
        notif = _config.setdefault(
            "notifications",
            {
                "push_enabled": True,
                "sound_enabled": True,
                "discord_dm_user_id": "",
                "discord_webhook_url": "",
            },
        )
        if push_enabled is not None:
            notif["push_enabled"] = bool(push_enabled)
        if sound_enabled is not None:
            notif["sound_enabled"] = bool(sound_enabled)
        if discord_dm_user_id is not None:
            notif["discord_dm_user_id"] = discord_dm_user_id.strip()
        if discord_webhook_url is not None:
            notif["discord_webhook_url"] = discord_webhook_url.strip()
        _save_unlocked()


# ── Account management ──────────────────────────────────────────────────────

def _export_account(acc: dict) -> dict:
    copy = json.loads(json.dumps(acc))
    enc = copy.get("token_enc", "")
    copy["token"] = decrypt_secret(enc) if enc else copy.get("token", "")
    return copy


def get_accounts() -> list[dict]:
    with _lock:
        return [_export_account(acc) for acc in _config.get("accounts", {}).values()]


def get_account(account_id: str) -> dict:
    with _lock:
        acc = _config.get("accounts", {}).get(account_id)
        return _export_account(acc) if acc else {}


def add_account(token: str) -> dict:
    token = token.strip()
    if not token:
        return {}
    acc_id = derive_account_id(token)
    uid = _extract_user_id(token)
    enc = encrypt_secret(token)
    with _lock:
        accounts = _config.setdefault("accounts", {})
        if acc_id in accounts:
            accounts[acc_id]["token_enc"] = enc
            accounts[acc_id].pop("token", None)
            if uid and not accounts[acc_id].get("user_id"):
                accounts[acc_id]["user_id"] = uid
        else:
            accounts[acc_id] = _default_account(acc_id, enc, user_id=uid)
        _save_unlocked()
        return _export_account(accounts[acc_id])


def remove_account(account_id: str) -> bool:
    with _lock:
        accounts = _config.get("accounts", {})
        if account_id in accounts:
            del accounts[account_id]
            _save_unlocked()
            return True
    return False


def update_account_profile(account_id: str, username: str, user_id: str = ""):
    with _lock:
        acc = _config.get("accounts", {}).get(account_id)
        if not acc:
            return
        changed = False
        if username and acc.get("username") != username:
            acc["username"] = username
            changed = True
        if user_id and acc.get("user_id") != user_id:
            acc["user_id"] = user_id
            changed = True
        if changed:
            _save_unlocked()


# ── Per-account server management ───────────────────────────────────────────

def get_server(account_id: str, guild_id: str) -> dict:
    with _lock:
        srv = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id, {})
        )
        return json.loads(json.dumps(srv)) if srv else {}


def ensure_server(account_id: str, guild_id: str, name: str = "") -> dict:
    with _lock:
        acc = _config.get("accounts", {}).get(account_id)
        if not acc:
            return {}
        servers = acc.setdefault("servers", {})
        if guild_id not in servers:
            servers[guild_id] = _default_server(guild_id, name)
            _save_unlocked()
        elif name and not servers[guild_id].get("name"):
            servers[guild_id]["name"] = name
            _save_unlocked()
        return json.loads(json.dumps(servers[guild_id]))


def ensure_servers_batch(account_id: str, guilds: list[dict]) -> int:
    """Register or update many guilds in one atomic config write."""
    added = 0
    changed = False
    with _lock:
        acc = _config.get("accounts", {}).get(account_id)
        if not acc:
            return 0
        servers = acc.setdefault("servers", {})
        for g in guilds:
            gid = str(g.get("id", ""))
            name = str(g.get("name", ""))
            if not gid:
                continue
            if gid not in servers:
                servers[gid] = _default_server(gid, name)
                added += 1
                changed = True
            elif name and servers[gid].get("name") != name:
                servers[gid]["name"] = name
                changed = True
        if changed:
            _save_unlocked()
    return added


def set_server_enabled(account_id: str, guild_id: str, enabled: bool):
    with _lock:
        srv = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id)
        )
        if srv is not None:
            srv["enabled"] = bool(enabled)
            _save_unlocked()


def get_all_servers(account_id: str) -> dict:
    with _lock:
        servers = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
        )
        return json.loads(json.dumps(servers))


# ── Prefix management ───────────────────────────────────────────────────────

def add_prefix(account_id: str, guild_id: str, prefix: str) -> bool:
    prefix = prefix.strip().lower()[:64]
    if not prefix:
        return False
    with _lock:
        srv = _ensure_server_no_lock(account_id, guild_id)
        if srv is None:
            return False
        lst = srv["prefixes"]
        if prefix not in lst:
            lst.append(prefix)
            _save_unlocked()
            return True
    return False


def remove_prefix(account_id: str, guild_id: str, prefix: str) -> bool:
    prefix = prefix.strip().lower()
    with _lock:
        srv = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id)
        )
        if srv and prefix in srv["prefixes"]:
            srv["prefixes"].remove(prefix)
            _save_unlocked()
            return True
    return False


def get_prefixes(account_id: str, guild_id: str) -> list:
    with _lock:
        return list(
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id, {})
            .get("prefixes", [])
        )


# ── Tracked users ────────────────────────────────────────────────────────────

def add_tracked_user(account_id: str, guild_id: str, user_id: str, username: str = "") -> bool:
    user_id = user_id.strip()
    if not is_valid_snowflake(user_id):
        return False
    with _lock:
        srv = _ensure_server_no_lock(account_id, guild_id)
        if srv is None:
            return False
        lst = srv["tracked_users"]
        entry = {"id": user_id, "name": username}
        if not any((u["id"] == user_id if isinstance(u, dict) else u == user_id) for u in lst):
            lst.append(entry)
            _save_unlocked()
            return True
    return False


def remove_tracked_user(account_id: str, guild_id: str, user_id: str) -> bool:
    with _lock:
        srv = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id)
        )
        if srv:
            lst = srv["tracked_users"]
            for i, u in enumerate(lst):
                uid = u["id"] if isinstance(u, dict) else u
                if uid == user_id:
                    lst.pop(i)
                    _save_unlocked()
                    return True
    return False


def get_tracked_users(account_id: str, guild_id: str) -> list:
    with _lock:
        return list(
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id, {})
            .get("tracked_users", [])
        )


# ── Tracked roles ────────────────────────────────────────────────────────────

def add_tracked_role(account_id: str, guild_id: str, role_id: str, role_name: str = "") -> bool:
    role_id = role_id.strip()
    if not is_valid_snowflake(role_id):
        return False
    with _lock:
        srv = _ensure_server_no_lock(account_id, guild_id)
        if srv is None:
            return False
        lst = srv["tracked_roles"]
        entry = {"id": role_id, "name": role_name}
        if not any((r["id"] == role_id if isinstance(r, dict) else r == role_id) for r in lst):
            lst.append(entry)
            _save_unlocked()
            return True
    return False


def remove_tracked_role(account_id: str, guild_id: str, role_id: str) -> bool:
    with _lock:
        srv = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id)
        )
        if srv:
            lst = srv["tracked_roles"]
            for i, r in enumerate(lst):
                rid = r["id"] if isinstance(r, dict) else r
                if rid == role_id:
                    lst.pop(i)
                    _save_unlocked()
                    return True
    return False


def get_tracked_roles(account_id: str, guild_id: str) -> list:
    with _lock:
        return list(
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id, {})
            .get("tracked_roles", [])
        )


# ── Ticket amount range (Min - Max) ──────────────────────────────────────────

def get_amount_range(account_id: str, guild_id: str) -> tuple[float, float]:
    with _lock:
        srv = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id, {})
        )
        try:
            mn = max(0.0, float(srv.get("min_amount", 0.0) or 0.0))
        except (TypeError, ValueError):
            mn = 0.0
        try:
            mx = max(0.0, float(srv.get("max_amount", 0.0) or 0.0))
        except (TypeError, ValueError):
            mx = 0.0
        return mn, mx


def set_amount_range(account_id: str, guild_id: str, min_amount: float, max_amount: float):
    try:
        mn = max(0.0, min(1_000_000_000.0, float(min_amount)))
    except (TypeError, ValueError):
        mn = 0.0
    try:
        mx = max(0.0, min(1_000_000_000.0, float(max_amount)))
    except (TypeError, ValueError):
        mx = 0.0
    with _lock:
        srv = _ensure_server_no_lock(account_id, guild_id)
        if srv is not None:
            srv["min_amount"] = mn
            srv["max_amount"] = mx
            _save_unlocked()


def get_min_amount(account_id: str, guild_id: str) -> float:
    return get_amount_range(account_id, guild_id)[0]


def set_min_amount(account_id: str, guild_id: str, amount: float):
    _, mx = get_amount_range(account_id, guild_id)
    set_amount_range(account_id, guild_id, amount, mx)


# ── Claim mode & command ─────────────────────────────────────────────────────

def get_claim_mode(account_id: str, guild_id: str) -> str:
    with _lock:
        raw = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id, {})
            .get("claim_mode", "button")
        )
        return "command" if str(raw).lower() == "command" else "button"


def set_claim_mode(account_id: str, guild_id: str, mode: str):
    clean_mode = "command" if str(mode).lower() == "command" else "button"
    with _lock:
        srv = _ensure_server_no_lock(account_id, guild_id)
        if srv is not None:
            srv["claim_mode"] = clean_mode
            _save_unlocked()


def get_claim_command(account_id: str, guild_id: str) -> str:
    with _lock:
        raw = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id, {})
            .get("claim_command", ",c")
        )
        val = str(raw or "").strip()
        return val or ",c"


def set_claim_command(account_id: str, guild_id: str, command: str):
    clean_cmd = str(command or "").strip()[:100] or ",c"
    with _lock:
        srv = _ensure_server_no_lock(account_id, guild_id)
        if srv is not None:
            srv["claim_command"] = clean_cmd
            _save_unlocked()


# ── Notification channel ────────────────────────────────────────────────────

def set_notification_channel(account_id: str, guild_id: str, channel_id: int):
    with _lock:
        srv = (
            _config.get("accounts", {})
            .get(account_id, {})
            .get("servers", {})
            .get(guild_id)
        )
        if srv is not None:
            srv["notification_channel_id"] = channel_id
            _save_unlocked()


# ── Internal ─────────────────────────────────────────────────────────────────

def _ensure_server_no_lock(account_id: str, guild_id: str):
    """Ensure a server entry exists under an account (call only while _lock is held)."""
    acc = _config.get("accounts", {}).get(account_id)
    if acc is None:
        return None
    servers = acc.setdefault("servers", {})
    if guild_id not in servers:
        servers[guild_id] = _default_server(guild_id)
    return servers[guild_id]
