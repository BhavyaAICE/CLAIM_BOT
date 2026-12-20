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
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

from kivy.utils import platform

from app.services import bot_engine, notifier
from app.utils import config_manager as cfg

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 50555
_BASE_URL = f"http://{BRIDGE_HOST}:{BRIDGE_PORT}"
_TOKEN_PATH = cfg.CONFIG_DIR / ".ipc_token"
_MAX_BODY_BYTES = 16 * 1024
_SERVICE_BOOT_GRACE_SEC = 6.0

_server: Optional[ThreadingHTTPServer] = None
_ipc_token_cache: Optional[str] = None
_ipc_lock = threading.Lock()
_service_starter: Optional[Callable[[str], None]] = None
_service_resumer: Optional[Callable[[], None]] = None
_service_stopper: Optional[Callable[[], None]] = None
_server_shutting_down = False
_startup_ts = 0.0
_remote_ever_connected = False
_using_fallback = False
_starter_retried = False
_service_wanted = False
_pending_start_all = False
_pending_accounts: set[str] = set()


def set_service_starter(fn: Optional[Callable[[str], None]]):
    """Register callback to (re)start the Android foreground service."""
    global _service_starter
    _service_starter = fn


def set_service_stopper(fn: Optional[Callable[[], None]]):
    """Register callback inside service_ticketbot.py to stop foreground monitoring."""
    global _service_stopper
    _service_stopper = fn


def set_service_lifecycle(resumer: Optional[Callable[[], None]], stopper: Optional[Callable[[], None]]):
    """Register resume/stop callbacks inside service_ticketbot.py."""
    global _service_resumer, _service_stopper
    _service_resumer = resumer
    _service_stopper = stopper


def set_server_shutting_down(shutting_down: bool):
    global _server_shutting_down
    _server_shutting_down = bool(shutting_down)


def _get_ipc_token(force_reload: bool = False) -> str:
    """Return shared app-local 32-byte hex secret used to authenticate localhost IPC."""
    global _ipc_token_cache
    with _ipc_lock:
        if _ipc_token_cache and not force_reload:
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
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(str(_TOKEN_PATH), flags, 0o600)
            try:
                os.write(fd, token.encode("utf-8"))
            finally:
                os.close(fd)
            _ipc_token_cache = token
            return token
        except FileExistsError:
            try:
                val = _TOKEN_PATH.read_text(encoding="utf-8").strip()
                if len(val) >= 32:
                    _ipc_token_cache = val
                    return val
            except OSError:
                pass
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
    """True on Android UI process unless in-process fallback is active."""
    return platform == "android" and not _using_fallback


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
        if _service_resumer:
            _service_resumer()
        cfg.load()
        cfg.set_monitoring_active(True)
        bot_engine.start_account(aid)
    elif action == "stop_account" and aid:
        bot_engine.stop_account(aid)
        if not bot_engine.is_any_running():
            cfg.set_monitoring_active(False)
            if _service_stopper:
                _service_stopper()
    elif action == "remove_account" and aid:
        bot_engine.remove_runner(aid)
        cfg.load()
        if not bot_engine.is_any_running():
            cfg.set_monitoring_active(False)
            if _service_stopper:
                _service_stopper()
    elif action == "start_all":
        if _service_resumer:
            _service_resumer()
        cfg.load()
        cfg.set_monitoring_active(True)
        bot_engine.start_all()
    elif action == "stop_all":
        bot_engine.stop_all()
        cfg.set_monitoring_active(False)
        if _service_stopper:
            _service_stopper()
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
        provided = self.headers.get("X-Bridge-Token", "")
        if not provided:
            return False
        expected = _get_ipc_token()
        if hmac.compare_digest(provided, expected):
            return True
        expected = _get_ipc_token(force_reload=True)
        return hmac.compare_digest(provided, expected)

    def _send_json(self, code: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if _server_shutting_down:
            self._send_json(503, {"error": "shutting down"})
            return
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
        if _server_shutting_down:
            self._send_json(503, {"error": "shutting down"})
            return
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


def stop_server():
    """Shut down the localhost IPC server cleanly."""
    global _server
    srv = _server
    _server = None
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass


# ── Client API (used by main.py on both Desktop and Android) ─────────────────

def _remote_get(path: str) -> Optional[dict]:
    for reload_tok in (False, True):
        for attempt in range(2):
            try:
                req = urllib.request.Request(
                    f"{_BASE_URL}{path}",
                    headers={"X-Bridge-Token": _get_ipc_token(force_reload=reload_tok)},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=1.5) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                if err.code == 401 and not reload_tok:
                    break
                return None
            except Exception:
                if attempt == 0 and _remote_ever_connected:
                    time.sleep(0.08)
                    continue
                return None
    return None


def _remote_post(path: str, payload: dict) -> tuple[bool, int]:
    data = json.dumps(payload).encode("utf-8")
    for reload_tok in (False, True):
        try:
            req = urllib.request.Request(
                f"{_BASE_URL}{path}",
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "X-Bridge-Token": _get_ipc_token(force_reload=reload_tok),
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2.0):
                return True, 200
        except urllib.error.HTTPError as err:
            if err.code == 401 and not reload_tok:
                continue
            return False, err.code
        except Exception:
            return False, 0
    return False, 0


def _try_recover_service(arg: str = "start_all"):
    global _starter_retried
    if not _starter_retried and _service_starter is not None:
        _starter_retried = True
        try:
            _service_starter(arg)
        except Exception:
            pass


def _synthetic_snapshot(status_msg: str = "", starting_accounts: bool = False) -> dict:
    accounts = cfg.get_accounts()
    runners = []
    any_run = False
    for acc in accounts:
        aid = acc["id"]
        is_pending = starting_accounts and (_pending_start_all or aid in _pending_accounts)
        if is_pending:
            any_run = True
        runners.append(
            {
                "account_id": aid,
                "display_name": f"@{acc['username']}" if acc.get("username") else f"ID {acc.get('user_id') or aid[:6]}",
                "username": acc.get("username", ""),
                "user_id": acc.get("user_id", ""),
                "is_running": is_pending,
                "is_connected": False,
                "guild_count": len(acc.get("servers", {})),
                "last_error": status_msg if not is_pending else "",
            }
        )
    return {
        "runners": runners,
        "any_running": any_run,
        "total_claimed": bot_engine.state.total_claimed,
        "claims": bot_engine.state.get_claims(),
    }


def _sync_local_running_to_service(remote_data: dict) -> bool:
    """Hand over local fallback bots to the foreground service before stopping local runners."""
    if remote_data.get("any_running"):
        bot_engine.stop_all()
        return True

    handed_over = True
    local_running = [r.account_id for r in bot_engine.get_all_runners() if r.is_running]
    if local_running:
        for aid in local_running:
            ok, _ = _remote_post("/action", {"action": "start_account", "account_id": aid})
            if not ok:
                handed_over = False
    elif _pending_start_all:
        ok, _ = _remote_post("/action", {"action": "start_all"})
        handed_over = ok
    elif _pending_accounts:
        for aid in list(_pending_accounts):
            ok, _ = _remote_post("/action", {"action": "start_account", "account_id": aid})
            if not ok:
                handed_over = False

    if handed_over:
        bot_engine.stop_all()
    return handed_over


def _start_pending_local():
    cfg.load_if_changed()
    if _pending_start_all:
        bot_engine.start_all()
    else:
        for aid in list(_pending_accounts):
            bot_engine.start_account(aid)


def get_snapshot() -> dict:
    global _remote_ever_connected, _using_fallback, _service_wanted, _pending_start_all
    if platform == "android":
        data = _remote_get("/status")
        if data and "runners" in data:
            _remote_ever_connected = True
            if _using_fallback:
                if _sync_local_running_to_service(data):
                    _using_fallback = False
                    refreshed = _remote_get("/status")
                    if refreshed and "runners" in refreshed:
                        data = refreshed
                else:
                    return build_local_snapshot()
            cfg.load_if_changed()
            return data

        if _using_fallback:
            return build_local_snapshot()

        cfg.load_if_changed()
        monitoring_active = cfg.get_monitoring_active()
        if not _service_wanted and not monitoring_active:
            return _synthetic_snapshot("")

        if monitoring_active and not _service_wanted:
            _service_wanted = True
            if not _pending_accounts:
                _pending_start_all = True

        accounts = cfg.get_accounts()
        if not accounts:
            return _synthetic_snapshot("")

        start_arg = "start_all" if (_pending_start_all or not _pending_accounts) else f"start:{next(iter(_pending_accounts))}"
        _try_recover_service(start_arg)

        if _startup_ts > 0 and (time.monotonic() - _startup_ts) > _SERVICE_BOOT_GRACE_SEC:
            _using_fallback = True
            _start_pending_local()
            return build_local_snapshot()

        return _synthetic_snapshot("Starting background service...", starting_accounts=True)
    return build_local_snapshot()


def _dispatch_start(payload: dict, start_service_arg: str, local_fn: Callable[[], None]):
    global _remote_ever_connected, _using_fallback, _startup_ts, _starter_retried, _service_wanted
    if platform != "android":
        local_fn()
        return

    _service_wanted = True
    _startup_ts = time.monotonic()
    _starter_retried = False
    cfg.set_monitoring_active(True)

    ok, code = _remote_post("/action", payload)
    if ok:
        _remote_ever_connected = True
        if _using_fallback:
            _using_fallback = False
            bot_engine.stop_all()
        return

    if code == 503:
        time.sleep(0.35)

    _try_recover_service(start_service_arg)

    # Wait briefly off the UI thread for ServiceTicketbot to come up and accept the command
    for _ in range(12):
        if not _service_wanted:
            return
        time.sleep(0.25)
        ok, _ = _remote_post("/action", payload)
        if ok:
            _remote_ever_connected = True
            if _using_fallback:
                _using_fallback = False
                bot_engine.stop_all()
            return

    if _service_wanted:
        _using_fallback = True
        local_fn()


def start_account(account_id: str):
    _pending_accounts.add(account_id)
    def _local():
        cfg.load_if_changed()
        bot_engine.start_account(account_id)
    _dispatch_start({"action": "start_account", "account_id": account_id}, f"start:{account_id}", _local)


def stop_account(account_id: str):
    global _using_fallback, _service_wanted, _pending_start_all
    _pending_accounts.discard(account_id)
    _pending_start_all = False
    if platform == "android":
        bot_engine.stop_account(account_id)
        ok, _ = _remote_post("/action", {"action": "stop_account", "account_id": account_id})
        if ok:
            data = _remote_get("/status")
            if data and not data.get("any_running"):
                _service_wanted = False
                _using_fallback = False
                cfg.set_monitoring_active(False)
        elif not bot_engine.is_any_running():
            _service_wanted = False
            _using_fallback = False
            cfg.set_monitoring_active(False)
    else:
        bot_engine.stop_account(account_id)


def remove_account(account_id: str):
    _pending_accounts.discard(account_id)
    if platform == "android":
        bot_engine.remove_runner(account_id)
        _remote_post("/action", {"action": "remove_account", "account_id": account_id})
    else:
        bot_engine.remove_runner(account_id)


def start_all():
    global _pending_start_all
    _pending_start_all = True
    def _local():
        cfg.load_if_changed()
        bot_engine.start_all()
    _dispatch_start({"action": "start_all"}, "start_all", _local)


def stop_all():
    global _using_fallback, _starter_retried, _service_wanted, _pending_start_all
    _service_wanted = False
    _pending_start_all = False
    _pending_accounts.clear()
    _using_fallback = False
    _starter_retried = False
    cfg.set_monitoring_active(False)
    bot_engine.stop_all()
    if platform == "android":
        _remote_post("/action", {"action": "stop_all"})


def reload_config():
    def _local():
        cfg.load_if_changed()
        bot_engine.sync_runners_with_config()
    if platform == "android":
        ok, _ = _remote_post("/action", {"action": "reload_config"})
        if not ok:
            _local()
    else:
        _local()


def test_notification():
    def _local():
        cfg.load_if_changed()
        notifier.send_test_notification(clients=bot_engine.get_connected_clients())
    if platform == "android":
        ok, _ = _remote_post("/action", {"action": "test_notification"})
        if not ok:
            _local()
    else:
        _local()
