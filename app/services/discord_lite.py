"""
Lightweight pure-Python Discord User Gateway + REST client using aiohttp.
Replaces discord.py-self so the app compiles cleanly on Android (Buildozer)
without C-extension dependencies like curl_cffi.
"""

import asyncio
import base64
import json
import logging
import random
import ssl
import time
from typing import Any, Callable, Coroutine, Optional

import aiohttp
import certifi

log = logging.getLogger("discord-lite")
log.setLevel(logging.WARNING)

API_BASE = "https://discord.com/api/v9"
GATEWAY_URL = "wss://gateway.discord.gg/?v=9&encoding=json"
DISCORD_EPOCH_MS = 1420070400000

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_SUPER_PROPS = base64.b64encode(
    json.dumps(
        {
            "os": "Windows",
            "browser": "Chrome",
            "device": "",
            "system_locale": "en-US",
            "browser_user_agent": _USER_AGENT,
            "browser_version": "131.0.0.0",
            "os_version": "10",
            "referrer": "",
            "referring_domain": "",
            "referrer_current": "",
            "referring_domain_current": "",
            "release_channel": "stable",
            "client_build_number": 345678,
            "client_event_source": None,
        },
        separators=(",", ":"),
    ).encode("utf-8")
).decode("ascii")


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
        self._session: Optional[aiohttp.ClientSession] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._hb_task: Optional[asyncio.Task] = None
        self._ssl_ctx = ssl.create_default_context(cafile=certifi.where())

        self._handlers: dict[str, list[Callable[..., Coroutine[Any, Any, None]]]] = {}

    def on(self, event_name: str):
        """Decorator to register an async event handler."""
        def decorator(fn):
            self._handlers.setdefault(event_name, []).append(fn)
            return fn
        return decorator

    async def _emit(self, event_name: str, *args):
        for fn in self._handlers.get(event_name, []):
            try:
                await fn(*args)
            except Exception as e:
                log.warning(f"Handler error in {event_name}: {e}")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": self.token,
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
            "X-Super-Properties": _SUPER_PROPS,
            "X-Discord-Locale": "en-US",
        }

    # ── REST API ─────────────────────────────────────────────────────────

    async def _request(self, method: str, path: str, json_body: Any = None) -> tuple[int, Any]:
        if not self._session or self._session.closed:
            return 0, None
        url = f"{API_BASE}{path}"
        for attempt in range(3):
            try:
                async with self._session.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=json_body,
                    ssl=self._ssl_ctx,
                    timeout=aiohttp.ClientTimeout(total=12),
                ) as resp:
                    if resp.status == 401:
                        raise LoginError("Unauthorized (token invalid or revoked)")
                    if resp.status == 429:
                        try:
                            data = await resp.json()
                            retry_after = float(data.get("retry_after", 1.0))
                        except Exception:
                            retry_after = 1.0
                        await asyncio.sleep(min(max(retry_after, 0.2), 5.0))
                        continue
                    if resp.status == 204:
                        return 204, None
                    try:
                        body = await resp.json()
                    except Exception:
                        body = await resp.text()
                    return resp.status, body
            except LoginError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                if attempt == 2:
                    log.warning(f"REST {method} {path} failed: {type(e).__name__}")
                    return 0, None
                await asyncio.sleep(0.5 * (attempt + 1))
        return 429, None

    async def get_channel_messages(self, channel_id: str, limit: int = 15) -> list[dict]:
        status, data = await self._request("GET", f"/channels/{channel_id}/messages?limit={limit}")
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
        status, body = await self._request("POST", "/interactions", json_body=payload)
        if status not in (200, 204):
            raise RuntimeError(f"Interaction HTTP {status}")

    async def send_channel_message(self, channel_id: str, content: str):
        status, body = await self._request(
            "POST",
            f"/channels/{channel_id}/messages",
            json_body={"content": content},
        )
        if status not in (200, 201):
            log.warning(f"send_channel_message HTTP {status}: {body}")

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
        connector = aiohttp.TCPConnector(ssl=self._ssl_ctx)
        async with aiohttp.ClientSession(connector=connector) as session:
            self._session = session
            backoff = 1.0
            while not self._closed:
                url = self.resume_gateway_url if str(self.resume_gateway_url).startswith("wss://") else GATEWAY_URL
                if "encoding=" not in url:
                    sep = "&" if "?" in url else "?"
                    url = f"{url}{sep}v=9&encoding=json"
                try:
                    async with session.ws_connect(
                        url,
                        max_msg_size=0,  # READY can exceed 4MB on large accounts
                        heartbeat=None,
                        ssl=self._ssl_ctx,
                        timeout=15.0,
                    ) as ws:
                        self._ws = ws
                        backoff = 1.0
                        await self._emit("connect")
                        await self._ws_loop(ws)
                except LoginError:
                    raise
                except asyncio.CancelledError:
                    break
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                    log.warning(f"Gateway network error: {type(e).__name__}")
                    await self._emit("network_error", f"Network error ({type(e).__name__}) — retrying")
                except Exception as e:
                    log.warning(f"Gateway loop exception: {type(e).__name__}")
                    await self._emit("network_error", f"Connection error — retrying")

                await self._stop_heartbeat()
                self._ws = None
                if self._closed:
                    break
                await self._emit("disconnect")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 20.0)

    async def close(self):
        self._closed = True
        await self._stop_heartbeat()
        if self._ws and not self._ws.closed:
            try:
                await self._ws.close()
            except Exception:
                pass

    async def _stop_heartbeat(self):
        if self._hb_task and not self._hb_task.done():
            self._hb_task.cancel()
            try:
                await self._hb_task
            except Exception:
                pass
        self._hb_task = None

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse, interval_ms: int):
        interval = max(5.0, interval_ms / 1000.0)
        # Initial jitter as recommended by Discord
        await asyncio.sleep(interval * random.uniform(0.1, 0.4))
        while not self._closed and not ws.closed:
            try:
                await ws.send_json({"op": 1, "d": self._seq})
            except Exception:
                break
            await asyncio.sleep(interval)

    async def _send_identify(self, ws: aiohttp.ClientWebSocketResponse):
        payload = {
            "op": 2,
            "d": {
                "token": self.token,
                "capabilities": 30717,
                "properties": {
                    "os": "Windows",
                    "browser": "Chrome",
                    "device": "",
                    "system_locale": "en-US",
                    "browser_user_agent": _USER_AGENT,
                    "browser_version": "131.0.0.0",
                    "os_version": "10",
                    "release_channel": "stable",
                    "client_build_number": 345678,
                },
                "presence": {
                    "status": "online",
                    "since": 0,
                    "activities": [],
                    "afk": False,
                },
                "compress": False,
                "client_state": {"guild_versions": {}},
            },
        }
        await ws.send_json(payload)

    async def _send_resume(self, ws: aiohttp.ClientWebSocketResponse):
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

    async def _ws_loop(self, ws: aiohttp.ClientWebSocketResponse):
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    packet = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                await self._handle_packet(ws, packet)
            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break

        if ws.close_code in (4004, 4010, 4011, 4012, 4013, 4014):
            if ws.close_code == 4004:
                raise LoginError("Authentication failed (Invalid token)")

    async def _handle_packet(self, ws: aiohttp.ClientWebSocketResponse, packet: dict):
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
            if not resumable:
                self.session_id = ""
                self._seq = None
                await asyncio.sleep(random.uniform(1.5, 3.0))
            await self._send_identify(ws)

        elif op == 0 and t:
            await self._handle_dispatch(t, d or {})

    async def _handle_dispatch(self, event: str, d: dict):
        if event == "READY":
            self.user = d.get("user") or {}
            self.session_id = d.get("session_id", "")
            self.resume_gateway_url = d.get("resume_gateway_url", "")
            self._cache_ready_guilds(d.get("guilds", []))
            await self._emit("ready")

        elif event == "RESUMED":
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
