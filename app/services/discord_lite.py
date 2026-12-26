"""
Lightweight pure-Python Discord User Gateway + REST client using Python stdlib
(asyncio + ssl + urllib) and certifi. Zero C-extension dependencies so
Buildozer compiles cleanly on any Python version for Android.
"""

import asyncio
import base64
import gzip
import hashlib
import http.client
import json
import logging
import os
import random
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Callable, Coroutine, Optional

import certifi

log = logging.getLogger("discord-lite")
log.setLevel(logging.WARNING)

API_BASE = "https://discord.com/api/v9"
GATEWAY_URL = "wss://gateway.discord.gg/?v=9&encoding=json&compress=zlib-stream"
DISCORD_EPOCH_MS = 1420070400000
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)
_BROWSER_VERSION = "136.0.0.0"
_FALLBACK_BUILD_NUMBER = 698700
_client_props_lock = threading.Lock()
_cached_build_number: Optional[int] = None
_cached_seed_cookies: dict[str, str] = {}


def _bootstrap_client_context(ssl_ctx: ssl.SSLContext) -> tuple[int, dict[str, str]]:
    """Fetch Discord Web's live BUILD_NUMBER and seed __dcfduid/__sdcfduid cookies once per process."""
    global _cached_build_number
    if _cached_build_number is not None and _cached_seed_cookies:
        return _cached_build_number, dict(_cached_seed_cookies)
    with _client_props_lock:
        if _cached_build_number is not None and _cached_seed_cookies:
            return _cached_build_number, dict(_cached_seed_cookies)
        import re as _re
        for page_url in ("https://discord.com/app", "https://discord.com/login"):
            try:
                req = urllib.request.Request(
                    page_url,
                    headers={
                        "User-Agent": _USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                )
                with urllib.request.urlopen(req, timeout=3.5, context=ssl_ctx) as resp:
                    for hdr_v in resp.headers.get_all("Set-Cookie") or []:
                        if "=" in hdr_v:
                            nv = hdr_v.split(";", 1)[0].strip()
                            ck, cv = nv.split("=", 1)
                            if ck and cv:
                                _cached_seed_cookies[ck.strip()] = cv.strip()
                    html = resp.read(300 * 1024).decode("utf-8", errors="replace")
                m = _re.search(r'"BUILD_NUMBER"\s*:\s*"(\d{5,7})"', html)
                if m:
                    _cached_build_number = int(m.group(1))
                    return _cached_build_number, dict(_cached_seed_cookies)
            except Exception:
                continue
        if _cached_build_number is None:
            _cached_build_number = _FALLBACK_BUILD_NUMBER
        return _cached_build_number, dict(_cached_seed_cookies)


def _build_client_props(build_number: int) -> dict[str, Any]:
    return {
        "os": "Windows",
        "browser": "Chrome",
        "device": "",
        "system_locale": "en-US",
        "browser_user_agent": _USER_AGENT,
        "browser_version": _BROWSER_VERSION,
        "os_version": "10",
        "referrer": "",
        "referring_domain": "",
        "referrer_current": "",
        "referring_domain_current": "",
        "release_channel": "stable",
        "client_build_number": build_number,
        "client_event_source": None,
    }


def _encode_super_props(build_number: int) -> str:
    return base64.b64encode(
        json.dumps(_build_client_props(build_number), separators=(",", ":")).encode("utf-8")
    ).decode("ascii")


_SUPER_PROPS = _encode_super_props(_FALLBACK_BUILD_NUMBER)


def generate_nonce() -> str:
    ms = int(time.time() * 1000) - DISCORD_EPOCH_MS
    return str((ms << 22) | random.randint(0, 0x3FFFFF))


def iter_buttons(components: list[dict]) -> list[dict]:
    """Recursively extract clickable interactive button dicts (type == 2, non-URL) from components."""
    found: list[dict] = []
    if not isinstance(components, list):
        return found
    for comp in components:
        if not isinstance(comp, dict):
            continue
        if comp.get("type") == 2 and comp.get("style") != 5 and comp.get("custom_id"):
            found.append(comp)
        nested = comp.get("components")
        if isinstance(nested, list):
            found.extend(iter_buttons(nested))
    return found


class LoginError(Exception):
    """Raised when Discord rejects the token (4004 / 401)."""


def _mask_bytes(data: bytes, mask: bytes) -> bytes:
    """XOR-mask or unmask a WebSocket frame payload with a 4-byte key."""
    if not data:
        return b""
    m0, m1, m2, m3 = mask[0], mask[1], mask[2], mask[3]
    out = bytearray(len(data))
    out[0::4] = (b ^ m0 for b in data[0::4])
    out[1::4] = (b ^ m1 for b in data[1::4])
    out[2::4] = (b ^ m2 for b in data[2::4])
    out[3::4] = (b ^ m3 for b in data[3::4])
    return bytes(out)


class _StdlibWebSocket:
    """Minimal async RFC 6455 WebSocket client backed purely by asyncio streams."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._reader = reader
        self._writer = writer
        self._send_lock = asyncio.Lock()
        self.closed = False
        self.close_code: Optional[int] = None
        self._zlib_buf = bytearray()
        self._zlib_inflator = zlib.decompressobj()

    @classmethod
    async def connect(
        cls,
        url: str,
        ssl_ctx: ssl.SSLContext,
        timeout: float = 15.0,
        cookie_header: str = "",
    ) -> "_StdlibWebSocket":
        parsed = urllib.parse.urlsplit(url)
        use_tls = parsed.scheme == "wss"
        host = parsed.hostname
        if not host:
            raise ValueError(f"Invalid WebSocket URL: {url}")
        port = parsed.port or (443 if use_tls else 80)
        default_port = 443 if use_tls else 80
        host_header = host if port == default_port else f"{host}:{port}"
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                host,
                port,
                ssl=(ssl_ctx if use_tls else None),
                limit=4 * 1024 * 1024,
            ),
            timeout=timeout,
        )

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        cookie_line = f"Cookie: {cookie_header}\r\n" if cookie_header else ""
        req = (
            f"GET {target} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Origin: https://discord.com\r\n"
            f"Accept-Language: en-US,en;q=0.9\r\n"
            f"{cookie_line}"
            f"User-Agent: {_USER_AGENT}\r\n"
            f"\r\n"
        ).encode("ascii")

        try:
            writer.write(req)
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            raw_head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"),
                timeout=timeout,
            )
            header_lines = raw_head.decode("latin-1").split("\r\n")
            status_line = header_lines[0] if header_lines else ""
            if " 101 " not in status_line:
                raise OSError(f"WebSocket upgrade rejected: {status_line}")

            resp_headers: dict[str, str] = {}
            for line in header_lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    resp_headers[k.strip().lower()] = v.strip()

            if resp_headers.get("sec-websocket-accept") != expected_accept:
                raise OSError("WebSocket Sec-WebSocket-Accept mismatch")
        except Exception:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            raise

        return cls(reader, writer)

    async def _send_frame(self, opcode: int, data: bytes = b""):
        if self.closed:
            raise ConnectionResetError("WebSocket is closed")
        mask = os.urandom(4)
        n = len(data)
        first = 0x80 | (opcode & 0x0F)
        if n < 126:
            head = bytes([first, 0x80 | n])
        elif n < 65536:
            head = struct.pack("!BBH", first, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", first, 0x80 | 127, n)
        frame = head + mask + _mask_bytes(data, mask)
        async with self._send_lock:
            if self.closed:
                raise ConnectionResetError("WebSocket is closed")
            self._writer.write(frame)
            await self._writer.drain()

    async def send_json(self, obj: Any):
        payload = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        await self._send_frame(0x1, payload)

    async def close(self, code: int = 1000):
        if not self.closed:
            try:
                await self._send_frame(0x8, struct.pack("!H", code))
            except Exception:
                pass
            self.closed = True
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:
            pass

    async def recv_text(self) -> Optional[str]:
        """Read the next complete text frame (handling fragments and control frames)."""
        frag_opcode: Optional[int] = None
        frag_chunks: list[bytes] = []

        while not self.closed:
            try:
                b1, b2 = await self._reader.readexactly(2)
                fin = bool(b1 & 0x80)
                opcode = b1 & 0x0F
                masked = bool(b2 & 0x80)
                length = b2 & 0x7F
                if length == 126:
                    (length,) = struct.unpack("!H", await self._reader.readexactly(2))
                elif length == 127:
                    (length,) = struct.unpack("!Q", await self._reader.readexactly(8))
                mask_key = await self._reader.readexactly(4) if masked else b""
                payload = await self._reader.readexactly(length) if length else b""
            except (asyncio.IncompleteReadError, EOFError, ConnectionError, OSError):
                self.closed = True
                return None

            if masked and payload:
                payload = _mask_bytes(payload, mask_key)

            # Control frames (may arrive between fragments)
            if opcode == 0x8:
                if len(payload) >= 2:
                    (self.close_code,) = struct.unpack("!H", payload[:2])
                if not self.closed:
                    try:
                        await self._send_frame(0x8, payload[:2])
                    except Exception:
                        pass
                self.closed = True
                try:
                    self._writer.close()
                except Exception:
                    pass
                return None
            if opcode == 0x9:  # Ping
                try:
                    await self._send_frame(0xA, payload)
                except Exception:
                    self.closed = True
                    return None
                continue
            if opcode == 0xA:  # Pong
                continue

            if opcode in (0x1, 0x2):
                frag_opcode = opcode
                frag_chunks = [payload]
            elif opcode == 0x0:
                if frag_opcode is None:
                    continue
                frag_chunks.append(payload)
            else:
                continue

            if fin:
                full = b"".join(frag_chunks)
                cur_op = frag_opcode
                frag_opcode = None
                frag_chunks = []
                if cur_op == 0x1:
                    return full.decode("utf-8", errors="replace")
                if cur_op == 0x2:
                    self._zlib_buf.extend(full)
                    if len(full) >= 4 and full[-4:] == b"\x00\x00\xff\xff":
                        data = self._zlib_inflator.decompress(bytes(self._zlib_buf))
                        self._zlib_buf.clear()
                        return data.decode("utf-8", errors="replace")

        return None


class _KeepAliveDiscordHTTP:
    """Thread-safe persistent HTTPS keep-alive connection to discord.com:443."""

    def __init__(self, ssl_ctx: ssl.SSLContext, timeout: float = 12.0):
        self._ssl_ctx = ssl_ctx
        self._timeout = timeout
        self._lock = threading.Lock()
        self._conn: Optional[http.client.HTTPSConnection] = None
        self._last_used_ts: float = 0.0
        self._cookies: dict[str, str] = {}

    def _ensure_conn(self) -> http.client.HTTPSConnection:
        if self._conn is None:
            self._conn = http.client.HTTPSConnection(
                "discord.com", 443, timeout=self._timeout, context=self._ssl_ctx
            )
        return self._conn

    def _reset(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def warm(self):
        """Pre-establish or refresh TLS connection so ticket claims skip handshake latency."""
        with self._lock:
            try:
                if self._conn is not None and self._last_used_ts > 0 and (time.monotonic() - self._last_used_ts) > 45.0:
                    self._reset()
                conn = self._ensure_conn()
                if conn.sock is None:
                    conn.connect()
                self._last_used_ts = time.monotonic()
            except Exception:
                self._reset()

    def close(self):
        with self._lock:
            self._reset()

    def request_json(
        self,
        method: str,
        api_path: str,
        headers: dict[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        req_path = f"/api/v9{api_path}"
        data_bytes = (
            json.dumps(json_body, separators=(",", ":")).encode("utf-8")
            if json_body is not None
            else None
        )
        req_headers = dict(headers)
        req_headers.setdefault("Connection", "keep-alive")
        if data_bytes is None:
            req_headers.pop("Content-Type", None)

        with self._lock:
            if self._cookies and "Cookie" not in req_headers:
                req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
            last_err = None
            for _ in range(2):
                conn = self._ensure_conn()
                try:
                    conn.request(method, req_path, body=data_bytes, headers=req_headers)
                    resp = conn.getresponse()
                    status = resp.status
                    for hdr_k, hdr_v in resp.getheaders():
                        if hdr_k.lower() == "set-cookie" and "=" in hdr_v:
                            nv = hdr_v.split(";", 1)[0].strip()
                            ck, cv = nv.split("=", 1)
                            if ck and cv:
                                self._cookies[ck.strip()] = cv.strip()
                    raw = resp.read()
                    self._last_used_ts = time.monotonic()
                    if status == 204 or not raw:
                        return status, None
                    c_enc = (resp.getheader("Content-Encoding") or "").lower()
                    if "gzip" in c_enc:
                        raw = gzip.decompress(raw)
                    elif "deflate" in c_enc:
                        raw = zlib.decompress(raw)
                    text = raw.decode("utf-8", errors="replace")
                    try:
                        return status, json.loads(text)
                    except json.JSONDecodeError:
                        return status, text
                except (http.client.HTTPException, OSError, ssl.SSLError) as err:
                    last_err = err
                    self._reset()
            if last_err is not None:
                raise last_err
            return 0, None


class DiscordLiteClient:
    """Minimal async Discord Gateway + REST client for user tokens."""

    def __init__(self, token: str):
        self.token = token.strip()
        self.user: Optional[dict] = None
        self.session_id: str = ""
        self.resume_gateway_url: str = ""
        self.guilds: dict[str, dict] = {}       # guild_id -> {id, name}
        self.channels: dict[str, dict] = {}     # channel_id -> raw channel dict
        self.member_roles: dict[tuple[str, str], list[str]] = {}  # (guild_id, user_id) -> [role_ids]

        self._seq: Optional[int] = None
        self._closed = False
        self._ws: Optional[_StdlibWebSocket] = None
        self._hb_task: Optional[asyncio.Task] = None
        self._ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        self._http = _KeepAliveDiscordHTTP(self._ssl_ctx, timeout=12.0)
        self._build_number: int = _FALLBACK_BUILD_NUMBER
        self._super_props_b64: str = _encode_super_props(self._build_number)

        self._handlers: dict[str, list[Callable[..., Coroutine[Any, Any, None]]]] = {}

    def on(self, event_name: str):
        """Decorator to register an async event handler."""
        def decorator(fn):
            self._handlers.setdefault(event_name, []).append(fn)
            return fn
        return decorator

    async def _emit(self, event_name: str, *args):
        handlers = self._handlers.get(event_name, [])
        if event_name in ("channel_create", "message", "message_update"):
            for fn in handlers:
                async def _run(handler=fn):
                    try:
                        await handler(*args)
                    except Exception as e:
                        log.warning(f"Handler error in {event_name}: {e}")
                asyncio.create_task(_run())
            return
        for fn in handlers:
            try:
                await fn(*args)
            except Exception as e:
                log.warning(f"Handler error in {event_name}: {e}")

    def _headers(self, referer: str = "") -> dict[str, str]:
        return {
            "Authorization": self.token,
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://discord.com",
            "Referer": referer or "https://discord.com/channels/@me",
            "Sec-Ch-Ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "User-Agent": _USER_AGENT,
            "X-Super-Properties": self._super_props_b64,
            "X-Discord-Locale": "en-US",
            "X-Discord-Timezone": "UTC",
        }

    # ── REST API ─────────────────────────────────────────────────────────

    async def _request(self, method: str, path: str, json_body: Any = None, referer: str = "") -> tuple[int, Any]:
        if self._closed:
            return 0, None
        for attempt in range(3):
            try:
                status, body = await asyncio.to_thread(
                    self._http.request_json,
                    method,
                    path,
                    self._headers(referer=referer),
                    json_body,
                )
                if status == 401:
                    raise LoginError("Unauthorized (token invalid or revoked)")
                if status == 429:
                    retry_after = 1.0
                    if isinstance(body, dict):
                        try:
                            retry_after = float(body.get("retry_after", 1.0))
                        except Exception:
                            retry_after = 1.0
                    await asyncio.sleep(min(max(retry_after, 0.2), 5.0))
                    continue
                return status, body
            except LoginError:
                raise
            except (urllib.error.URLError, http.client.HTTPException, asyncio.TimeoutError, OSError) as e:
                if attempt == 2:
                    log.warning(f"REST {method} {path} failed: {type(e).__name__}")
                    return 0, None
                await asyncio.sleep(0.3 * (attempt + 1))
        return 429, None

    async def get_channel_messages(self, channel_id: str, limit: int = 15, guild_id: str = "") -> list[dict]:
        ref = f"https://discord.com/channels/{guild_id}/{channel_id}" if guild_id else f"https://discord.com/channels/@me/{channel_id}"
        status, data = await self._request("GET", f"/channels/{channel_id}/messages?limit={limit}", referer=ref)
        if status == 200 and isinstance(data, list):
            return data
        if status == 403:
            raise PermissionError(f"Forbidden reading channel {channel_id}")
        return []

    async def get_member_roles(self, guild_id: str, user_id: str) -> list[str]:
        key = (str(guild_id), str(user_id))
        if key in self.member_roles:
            return self.member_roles[key]
        status, data = await self._request("GET", f"/guilds/{guild_id}/members/{user_id}")
        if status == 200 and isinstance(data, dict):
            roles = [str(r) for r in data.get("roles", [])]
            self.member_roles[key] = roles
            return roles
        return []

    async def get_user_info(self, user_id: str) -> Optional[dict]:
        status, data = await self._request("GET", f"/users/{user_id}")
        if status == 200 and isinstance(data, dict):
            return data
        return None

    async def click_button(self, message: dict, button: dict, guild_id: str):
        """Send a component interaction (button click) to Discord."""
        custom_id = button.get("custom_id")
        if not custom_id:
            raise ValueError("Button has no custom_id")
        if not self.session_id:
            raise RuntimeError("Gateway session not ready yet")

        app_id = message.get("application_id") or message.get("author", {}).get("id")
        if not app_id:
            raise ValueError("Message missing application_id")
        payload = {
            "type": 3,
            "nonce": generate_nonce(),
            "guild_id": str(guild_id),
            "channel_id": str(message["channel_id"]),
            "message_flags": message.get("flags", 0),
            "message_id": str(message["id"]),
            "application_id": str(app_id),
            "session_id": self.session_id,
            "data": {
                "component_type": 2,
                "custom_id": custom_id,
            },
        }
        ref = f"https://discord.com/channels/{guild_id}/{message['channel_id']}"
        status, body = await self._request("POST", "/interactions", json_body=payload, referer=ref)
        if status not in (200, 204):
            raise RuntimeError(f"Interaction HTTP {status}")

    async def send_channel_message(self, channel_id: str, content: str, guild_id: str = "") -> tuple[int, Any]:
        ref = f"https://discord.com/channels/{guild_id}/{channel_id}" if guild_id else f"https://discord.com/channels/@me/{channel_id}"
        status, body = await self._request(
            "POST",
            f"/channels/{channel_id}/messages",
            json_body={
                "content": content,
                "nonce": generate_nonce(),
                "tts": False,
                "flags": 0,
            },
            referer=ref,
        )
        if status not in (200, 201):
            log.warning(f"send_channel_message HTTP {status}: {body}")
        return status, body

    async def send_dm(self, recipient_user_id: str, content: str):
        status, dm_ch = await self._request(
            "POST",
            "/users/@me/channels",
            json_body={"recipient_id": str(recipient_user_id)},
        )
        if status in (200, 201) and isinstance(dm_ch, dict) and dm_ch.get("id"):
            await self.send_channel_message(dm_ch["id"], content)
        else:
            log.warning(f"Failed to open DM with {recipient_user_id}: HTTP {status} {dm_ch}")

    # ── Gateway Lifecycle ────────────────────────────────────────────────

    async def start(self):
        self._closed = False
        self._build_number, seed_cookies = await asyncio.to_thread(_bootstrap_client_context, self._ssl_ctx)
        if seed_cookies:
            with self._http._lock:
                for k, v in seed_cookies.items():
                    self._http._cookies.setdefault(k, v)
        self._super_props_b64 = _encode_super_props(self._build_number)
        cookie_header = "; ".join(f"{k}={v}" for k, v in seed_cookies.items()) if seed_cookies else ""
        backoff = 2.0
        while not self._closed:
            can_resume = bool(self.session_id and self._seq is not None and str(self.resume_gateway_url).startswith("wss://"))
            url = self.resume_gateway_url if can_resume else GATEWAY_URL
            if "encoding=" not in url:
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}v=9&encoding=json&compress=zlib-stream"
            elif "compress=" not in url:
                url = f"{url}&compress=zlib-stream"
            ws: Optional[_StdlibWebSocket] = None
            try:
                ws = await _StdlibWebSocket.connect(url, ssl_ctx=self._ssl_ctx, timeout=15.0, cookie_header=cookie_header)
                self._ws = ws
                backoff = 2.0
                await self._emit("connect")
                await self._ws_loop(ws)
            except LoginError:
                raise
            except asyncio.CancelledError:
                break
            except (asyncio.TimeoutError, OSError, ValueError) as e:
                log.warning(f"Gateway network error: {type(e).__name__}")
                await self._emit("network_error", f"Network error ({type(e).__name__}) — retrying")
            except Exception as e:
                log.warning(f"Gateway loop exception: {type(e).__name__}")
                await self._emit("network_error", "Connection error — retrying")
            finally:
                await self._stop_heartbeat()
                if ws and not ws.closed:
                    await ws.close()
                self._ws = None

            if self._closed:
                break
            await self._emit("disconnect")
            await asyncio.sleep(backoff + random.uniform(0.2, 1.0))
            backoff = min(backoff * 2.0, 30.0)

    async def close(self):
        self._closed = True
        await self._stop_heartbeat()
        if self._ws and not self._ws.closed:
            try:
                await self._ws.close()
            except Exception:
                pass
        self._http.close()

    async def _stop_heartbeat(self):
        if self._hb_task and not self._hb_task.done():
            self._hb_task.cancel()
            try:
                await self._hb_task
            except Exception:
                pass
        self._hb_task = None

    async def _heartbeat_loop(self, ws: _StdlibWebSocket, interval_ms: int):
        interval = max(5.0, interval_ms / 1000.0)
        # Initial jitter as recommended by Discord
        await asyncio.sleep(interval * random.uniform(0.1, 0.4))
        while not self._closed and not ws.closed:
            try:
                await ws.send_json({"op": 1, "d": self._seq})
            except Exception:
                break
            await asyncio.sleep(interval)

    async def _send_identify(self, ws: _StdlibWebSocket):
        payload = {
            "op": 2,
            "d": {
                "token": self.token,
                "capabilities": 30717,
                "properties": _build_client_props(self._build_number),
                "presence": {
                    "status": "unknown",
                    "since": 0,
                    "activities": [],
                    "afk": False,
                },
                "compress": False,
                "client_state": {"guild_versions": {}},
            },
        }
        await ws.send_json(payload)

    async def _send_resume(self, ws: _StdlibWebSocket):
        await ws.send_json(
            {
                "op": 6,
                "d": {
                    "token": self.token,
                    "session_id": self.session_id,
                    "seq": self._seq,
                },
            }
        )

    async def _ws_loop(self, ws: _StdlibWebSocket):
        while not self._closed and not ws.closed:
            text = await ws.recv_text()
            if text is None:
                break
            try:
                packet = json.loads(text)
            except json.JSONDecodeError:
                continue
            await self._handle_packet(ws, packet)

        if ws.close_code is not None:
            log.warning(f"Gateway WebSocket closed with code={ws.close_code}")
        if ws.close_code == 4004:
            raise LoginError("Authentication failed (Invalid token)")

    async def _handle_packet(self, ws: _StdlibWebSocket, packet: dict):
        op = packet.get("op")
        seq = packet.get("s")
        if seq is not None:
            self._seq = seq
        t = packet.get("t")
        d = packet.get("d")

        if op == 10:  # Hello
            interval_ms = (d or {}).get("heartbeat_interval", 41250)
            await self._stop_heartbeat()
            self._hb_task = asyncio.create_task(self._heartbeat_loop(ws, interval_ms))
            if self.session_id and self._seq is not None:
                await self._send_resume(ws)
            else:
                await self._send_identify(ws)

        elif op == 1:  # Heartbeat request
            await ws.send_json({"op": 1, "d": self._seq})

        elif op == 7:  # Reconnect
            await ws.close()

        elif op == 9:  # Invalid Session
            resumable = bool(d)
            if resumable and self.session_id and self._seq is not None:
                await asyncio.sleep(random.uniform(0.5, 1.5))
                await self._send_resume(ws)
            else:
                self.session_id = ""
                self._seq = None
                self.resume_gateway_url = ""
                await asyncio.sleep(random.uniform(2.0, 4.5))
                await self._send_identify(ws)

        elif op == 0 and t:
            await self._handle_dispatch(t, d or {})

    async def _handle_dispatch(self, event: str, d: dict):
        if event == "READY":
            self.user = d.get("user") or {}
            self.session_id = d.get("session_id", "")
            self.resume_gateway_url = d.get("resume_gateway_url", "")
            self._cache_ready_guilds(d.get("guilds", []))
            asyncio.create_task(asyncio.to_thread(self._http.warm))
            await self._emit("ready")

        elif event == "RESUMED":
            asyncio.create_task(asyncio.to_thread(self._http.warm))
            await self._emit("resumed")

        elif event == "GUILD_CREATE":
            self._cache_guild(d)
            await self._emit("guild_available", d)

        elif event == "CHANNEL_CREATE":
            cid = str(d.get("id", ""))
            if cid:
                self.channels[cid] = d
            await self._emit("channel_create", d)

        elif event == "CHANNEL_UPDATE":
            cid = str(d.get("id", ""))
            if cid:
                self.channels[cid] = d

        elif event == "MESSAGE_CREATE":
            # Cache member roles if present on incoming message
            gid = d.get("guild_id")
            author = d.get("author") or {}
            member = d.get("member") or {}
            if gid and author.get("id") and isinstance(member.get("roles"), list):
                self.member_roles[(str(gid), str(author["id"]))] = [str(r) for r in member["roles"]]
            await self._emit("message", d)

        elif event == "MESSAGE_UPDATE":
            await self._emit("message_update", d)

    def _cache_ready_guilds(self, guilds: list[dict]):
        for g in guilds:
            self._cache_guild(g)

    def _cache_guild(self, g: dict):
        gid = str(g.get("id", ""))
        if not gid:
            return
        # User READY payload can store name under properties.name or directly under name
        props = g.get("properties") if isinstance(g.get("properties"), dict) else {}
        name = g.get("name") or props.get("name") or gid
        self.guilds[gid] = {"id": gid, "name": name}

        for ch in g.get("channels", []):
            cid = str(ch.get("id", ""))
            if cid:
                ch_copy = dict(ch)
                ch_copy.setdefault("guild_id", gid)
                self.channels[cid] = ch_copy

        for m in g.get("members", []):
            uid = str((m.get("user") or {}).get("id") or m.get("user_id") or "")
            if uid and isinstance(m.get("roles"), list):
                self.member_roles[(gid, uid)] = [str(r) for r in m["roles"]]
