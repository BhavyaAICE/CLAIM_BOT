"""
Service Bridge — unifies Desktop (direct in-process) and Android (authenticated localhost IPC)
so that on Android the bot runs strictly inside the foreground service
(service_ticketbot.py) while the UI (main.py) controls it over 127.0.0.1:50555.
"""

import hmac
import json
import os
import secrets
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from kivy.utils import platform

from app.services import bot_engine, notifier
from app.utils import config_manager as cfg

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 50555
_BASE_URL = f"http://{BRIDGE_HOST}:{BRIDGE_PORT}"
_TOKEN_PATH = cfg.CONFIG_DIR / ".ipc_token"
_MAX_BODY_BYTES = 16 * 1024

_server: Optional[ThreadingHTTPServer] = None
_ipc_token_cache: Optional[str] = None
_ipc_lock = threading.Lock()


def _get_ipc_token() -> str:
    """Return shared app-local 32-byte hex secret used to authenticate localhost IPC."""
    global _ipc_token_cache
    with _ipc_lock:
        if _ipc_token_cache:
            return _ipc_token_cache
        cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if _TOKEN_PATH.exists():
            try:
                val = _TOKEN_PATH.read_text(encoding="utf-8").strip()
                if len(val) >= 32:
                    _ipc_token_cache = val
                    return val
            except OSError:
                pass
        token = secrets.token_hex(32)
        tmp = _TOKEN_PATH.with_suffix(".tmp")
        tmp.write_text(token, encoding="utf-8")
        try:
            if os.name == "posix":
                os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, _TOKEN_PATH)
        try:
            if os.name == "posix":
                os.chmod(_TOKEN_PATH, 0o600)
        except OSError:
            pass
        _ipc_token_cache = token
        return token


def is_remote_mode() -> bool:
    """True on Android UI process where the bot lives in the foreground service."""
    return platform == "android"


def build_local_snapshot() -> dict:
    """Build a JSON-serializable snapshot from the live bot_engine in this process."""
    bot_engine.sync_all()
    runners = bot_engine.get_all_runners()
    return {
        "runners": [
            {
                "account_id": r.account_id,
                "display_name": r.display_name(),
                "username": r.username,
                "user_id": r.user_id,
                "is_running": r.is_running,
                "is_connected": r.is_connected,
                "guild_count": len(r.guilds),
                "last_error": r.last_error,
            }
            for r in runners
        ],
        "any_running": bot_engine.is_any_running(),
        "total_claimed": bot_engine.state.total_claimed,
        "claims": bot_engine.state.get_claims(),
    }


def _handle_action(payload: dict) -> dict:
    action = str(payload.get("action", ""))
    aid = str(payload.get("account_id", ""))

    if action == "start_account" and aid:
        cfg.load()
        bot_engine.start_account(aid)
    elif action == "stop_account" and aid:
        bot_engine.stop_account(aid)
    elif action == "remove_account" and aid:
        bot_engine.remove_runner(aid)
        cfg.load()
    elif action == "start_all":
        cfg.load()
        bot_engine.start_all()
    elif action == "stop_all":
        bot_engine.stop_all()
    elif action == "reload_config":
        cfg.load()
        bot_engine.sync_runners_with_config()
    elif action == "test_notification":
        cfg.load()
        notifier.send_test_notification(clients=bot_engine.get_connected_clients())
    else:
        return {"ok": False, "error": "unknown action"}

    return {"ok": True}


class _BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return  # Keep console clean

    def _is_authorized(self) -> bool:
        expected = _get_ipc_token()
        provided = self.headers.get("X-Bridge-Token", "")
        return bool(provided) and hmac.compare_digest(provided, expected)

    def _send_json(self, code: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._is_authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        if self.path == "/status":
            try:
                self._send_json(200, build_local_snapshot())
            except Exception as e:
                self._send_json(500, {"error": type(e).__name__})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if not self._is_authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        if self.path == "/action":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "invalid content-length"})
                return
            if length < 0 or length > _MAX_BODY_BYTES:
                self._send_json(413, {"error": "payload too large"})
                return
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("JSON object expected")
                self._send_json(200, _handle_action(payload))
            except Exception as e:
                self._send_json(400, {"error": type(e).__name__})
        else:
            self._send_json(404, {"error": "not found"})


def start_server():
    """Start the authenticated localhost IPC server inside service_ticketbot.py."""
    global _server
    if _server is not None:
        return
    _get_ipc_token()
    ThreadingHTTPServer.allow_reuse_address = True
    _server = ThreadingHTTPServer((BRIDGE_HOST, BRIDGE_PORT), _BridgeHandler)
    t = threading.Thread(target=_server.serve_forever, daemon=True)
    t.start()


# ── Client API (used by main.py on both Desktop and Android) ─────────────────

def _remote_get(path: str) -> Optional[dict]:
    try:
        req = urllib.request.Request(
            f"{_BASE_URL}{path}",
            headers={"X-Bridge-Token": _get_ipc_token()},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _remote_post(path: str, payload: dict) -> bool:
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{_BASE_URL}{path}",
            data=data,
            headers={
                "Content-Type": "application/json",
                "X-Bridge-Token": _get_ipc_token(),
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0):
            return True
    except Exception:
        return False


def get_snapshot() -> dict:
    if is_remote_mode():
        data = _remote_get("/status")
        if data and "runners" in data:
            cfg.load()
            return data
        accounts = cfg.get_accounts()
        return {
            "runners": [
                {
                    "account_id": acc["id"],
                    "display_name": f"@{acc['username']}" if acc.get("username") else f"ID {acc.get('user_id') or acc['id'][:6]}",
                    "username": acc.get("username", ""),
                    "user_id": acc.get("user_id", ""),
                    "is_running": False,
                    "is_connected": False,
                    "guild_count": len(acc.get("servers", {})),
                    "last_error": "Background service starting...",
                }
                for acc in accounts
            ],
            "any_running": False,
            "total_claimed": 0,
            "claims": [],
        }
    return build_local_snapshot()


def start_account(account_id: str):
    if is_remote_mode():
        _remote_post("/action", {"action": "start_account", "account_id": account_id})
    else:
        bot_engine.start_account(account_id)


def stop_account(account_id: str):
    if is_remote_mode():
        _remote_post("/action", {"action": "stop_account", "account_id": account_id})
    else:
        bot_engine.stop_account(account_id)


def remove_account(account_id: str):
    if is_remote_mode():
        _remote_post("/action", {"action": "remove_account", "account_id": account_id})
    else:
        bot_engine.remove_runner(account_id)


def start_all():
    if is_remote_mode():
        _remote_post("/action", {"action": "start_all"})
    else:
        bot_engine.start_all()


def stop_all():
    if is_remote_mode():
        _remote_post("/action", {"action": "stop_all"})
    else:
        bot_engine.stop_all()


def reload_config():
    if is_remote_mode():
        _remote_post("/action", {"action": "reload_config"})
    else:
        bot_engine.sync_runners_with_config()


def test_notification():
    if is_remote_mode():
        _remote_post("/action", {"action": "test_notification"})
    else:
        notifier.send_test_notification(clients=bot_engine.get_connected_clients())
