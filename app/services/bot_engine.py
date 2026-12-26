"""
Discord Self-Bot Engine — Multi-Account Ticket Auto-Claimer
Uses pure-Python DiscordLiteClient (stdlib asyncio/ssl/urllib) for clean Android APK builds.
"""

import asyncio
import logging
import re
import threading
from datetime import datetime
from typing import Callable, Optional

from app.services import notifier
from app.services.discord_lite import DiscordLiteClient, LoginError, iter_buttons
from app.utils import config_manager as cfg

log = logging.getLogger("bot-engine")
log.setLevel(logging.INFO)
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S"))
    log.addHandler(_handler)
log.propagate = False

_EMOJI_RE = re.compile(
    "["
    "\U0001F600-\U0001F64F"
    "\U0001F300-\U0001F5FF"
    "\U0001F680-\U0001F6FF"
    "\U0001F1E0-\U0001F1FF"
    "\U00002702-\U000027B0"
    "\U000024C2-\U0001F251"
    "\U0001f926-\U0001f937"
    "\U00010000-\U0010ffff"
    "\u2640-\u2642"
    "\u2600-\u2B55"
    "\u200d\u23cf\u23e9\u231a\ufe0f\u3030"
    "]+",
    flags=re.UNICODE,
)


def strip_emoji(text: str) -> str:
    return _EMOJI_RE.sub("", text).strip()


# ── Shared Observable State ──────────────────────────────────────────────────

class GlobalState:
    """Shared claim feed and event listeners across all accounts."""

    def __init__(self):
        self.claimed_tickets: list[dict] = []
        self.total_claimed = 0
        self._listeners: list[Callable] = []
        self._lock = threading.Lock()

    def add_listener(self, fn: Callable):
        if fn not in self._listeners:
            self._listeners.append(fn)

    def notify(self, event: str, data: dict = None):
        for fn in list(self._listeners):
            try:
                fn(event, data or {})
            except Exception:
                pass

    def add_claim(self, account_id: str, account_name: str, channel_name: str, guild_name: str, user_name: str = ""):
        with self._lock:
            entry = {
                "account_id": account_id,
                "account_name": account_name,
                "channel": channel_name,
                "guild": guild_name,
                "user": user_name,
                "time": datetime.now().strftime("%H:%M:%S"),
                "date": datetime.now().strftime("%Y-%m-%d"),
            }
            self.claimed_tickets.insert(0, entry)
            if len(self.claimed_tickets) > 100:
                self.claimed_tickets = self.claimed_tickets[:100]
            self.total_claimed += 1
        self.notify("ticket_claimed", entry)

    def get_claims(self) -> list[dict]:
        with self._lock:
            return list(self.claimed_tickets)


state = GlobalState()


# ── Filter Helpers ───────────────────────────────────────────────────────────

_PERM_VIEW_CHANNEL = 1 << 10
_PERM_SEND_MESSAGES = 1 << 11


def _get_ticket_opener_id(channel: dict) -> Optional[str]:
    """Identify the ticket opener user ID from channel permission overwrites."""
    for ow in channel.get("permission_overwrites", []):
        if ow.get("type") == 1:  # Member overwrite
            try:
                allow = int(ow.get("allow", "0"))
            except (ValueError, TypeError):
                allow = 0
            if allow & (_PERM_VIEW_CHANNEL | _PERM_SEND_MESSAGES):
                return str(ow.get("id"))
    return None


def _matches_prefix(channel_name: str, prefixes: list) -> bool:
    if not prefixes:
        return True
    name = channel_name.lower()
    return any(name.startswith(p.lower()) for p in prefixes)


def _matches_tracked_user(opener_id: str, tracked_users: list) -> bool:
    if not tracked_users:
        return True
    for u in tracked_users:
        uid = u["id"] if isinstance(u, dict) else u
        if str(opener_id) == str(uid):
            return True
    return False


def _matches_tracked_role(opener_roles: list[str], tracked_roles: list) -> bool:
    if not tracked_roles:
        return True
    role_set = {str(r) for r in opener_roles}
    for r in tracked_roles:
        rid = r["id"] if isinstance(r, dict) else r
        if str(rid) in role_set:
            return True
    return False


_AMOUNT_FIELD_KEYWORDS = (
    "amount",
    "how much",
    "deal value",
    "worth",
    "price",
    "budget",
    "total",
    "worth",
    "exchange",
    "deposit",
    "withdraw",
    "value",
    "deal",
    "sum",
)

_SKIP_FIELD_KEYWORDS = (
    "currency",
    "crypto",
    "payment app",
    "network",
    "chain",
    "method",
    "ticket id",
    "wallet",
    "address",
)

_RATE_OR_SKIP_RE = re.compile(
    r"(?:^|\b)(?:below|above|under|over|rate|rates|fee|fees|ticket\s*id|per\s*\$)\b|/\s*(?:\$|usd|usdt|inr|rs)",
    re.IGNORECASE,
)

_MONEY_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[$€£₹]\s*)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,4}))?\s*([kKmM])?(?:\s*(?:[$€£₹]|usd[tc]?|inr|rs))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _parse_money_value(text: str) -> Optional[float]:
    """Extract a realistic numeric ticket amount from text, ignoring snowflakes and rate notations."""
    if not text:
        return None
    cleaned = re.sub(r"<[@#&!]\d+>", " ", str(text))
    for line in cleaned.splitlines():
        s = line.strip().strip("`*")
        if not s or _RATE_OR_SKIP_RE.search(s):
            continue
        for m in _MONEY_NUM_RE.finditer(s):
            whole = m.group(1).replace(",", "")
            if len(whole) >= 11:
                continue  # Ignore Discord snowflakes / Ticket IDs
            frac = m.group(2) or ""
            suffix = (m.group(3) or "").lower()
            try:
                val = float(f"{whole}.{frac}" if frac else whole)
            except ValueError:
                continue
            if suffix == "k":
                val *= 1000.0
            elif suffix == "m":
                val *= 1_000_000.0
            if val > 0:
                return val
    return None


def _extract_ticket_amount(messages: list[dict]) -> Optional[float]:
    """Extract the ticket deal amount from embed fields (preferred) or message text."""
    # Priority 1: Embed fields whose name asks for amount / how much / value
    for msg in messages:
        for emb in msg.get("embeds", []) or []:
            if not isinstance(emb, dict):
                continue
            fields = emb.get("fields", []) or []
            for fld in fields:
                fname = strip_emoji(str(fld.get("name", ""))).lower()
                if any(sk in fname for sk in _SKIP_FIELD_KEYWORDS):
                    continue
                if any(kw in fname for kw in _AMOUNT_FIELD_KEYWORDS):
                    val = _parse_money_value(str(fld.get("value", "")))
                    if val is not None:
                        return val

    # Priority 2: Lines in embed description or message content mentioning amount keywords
    for msg in messages:
        chunks = [str(msg.get("content", ""))]
        for emb in msg.get("embeds", []) or []:
            if not isinstance(emb, dict):
                continue
            chunks.append(str(emb.get("description", "")))
            for fld in emb.get("fields", []) or []:
                chunks.append(f"{fld.get('name', '')} {fld.get('value', '')}")

        for chunk in chunks:
            lines = chunk.splitlines()
            for idx, line in enumerate(lines):
                low = strip_emoji(line).lower()
                if _RATE_OR_SKIP_RE.search(low):
                    continue
                if any(kw in low for kw in ("amount", "how much", "deal", "worth", "price", "total", "value")):
                    val = _parse_money_value(line)
                    if val is None and idx + 1 < len(lines):
                        val = _parse_money_value(lines[idx + 1])
                    if val is not None:
                        return val

    # Priority 3: Standalone currency-prefixed/suffixed value (e.g. "$200") excluding rate lines
    currency_re = re.compile(r"(?:[$€£₹]\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*([kKmM])?)|((\d+(?:,\d{3})*(?:\.\d+)?)\s*([kKmM])?\s*(?:\$|usd[tc]?|inr))", re.IGNORECASE)
    for msg in messages:
        texts = [str(msg.get("content", ""))]
        for emb in msg.get("embeds", []) or []:
            if isinstance(emb, dict):
                texts.append(str(emb.get("description", "")))
                for fld in emb.get("fields", []) or []:
                    texts.append(str(fld.get("value", "")))
        for txt in texts:
            for line in txt.splitlines():
                if _RATE_OR_SKIP_RE.search(line):
                    continue
                m = currency_re.search(line)
                if m:
                    num = (m.group(1) or m.group(3)).replace(",", "")
                    suf = (m.group(2) or m.group(4) or "").lower()
                    try:
                        val = float(num)
                        if suf == "k":
                            val *= 1000.0
                        elif suf == "m":
                            val *= 1_000_000.0
                        if val > 0:
                            return val
                    except ValueError:
                        pass
    return None


def _is_claim_button(button: dict) -> bool:
    if button.get("disabled", False):
        return False
    label = button.get("label") or ""
    if not label:
        return False
    cleaned = strip_emoji(label).lower()
    if not cleaned:
        return False
    return any(kw in cleaned for kw in cfg.get_claim_keywords())


_UNCLAIMED_SENTINELS = {
    "",
    "not claimed",
    "unclaimed",
    "none",
    "no one",
    "nobody",
    "n/a",
    "na",
    "-",
    "--",
    "waiting",
    "pending",
    "open",
    "available",
}

_CLAIMED_FIELD_KEYWORDS = (
    "claimed by",
    "ticket claimed",
    "claimed",
    "handler",
    "assigned to",
    "staff",
    "exchanger",
    "moderator",
)

_CLAIMED_LINE_RE = re.compile(
    r"(?:ticket\s+)?claimed\s+by\s*[:\-]?\s*(.+)",
    re.IGNORECASE,
)

_CLAIMED_PHRASE_RE = re.compile(
    r"\b(?:already\s+claimed|ticket\s+(?:has\s+been|is)\s+claimed|claimed\s+this\s+ticket)\b",
    re.IGNORECASE,
)


def _is_unclaimed_value(val: str) -> bool:
    cleaned = strip_emoji(str(val or "")).strip().strip("`*_:-").lower()
    return cleaned in _UNCLAIMED_SENTINELS


def _is_ticket_already_claimed(messages: list[dict], claim_cmd: str = ",c") -> bool:
    """Return True if messages show the ticket is already claimed or claim_cmd was already sent."""
    cmd_low = (claim_cmd or ",c").strip().lower()
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = str(msg.get("content") or "").strip()
        content_low = content.lower()
        if cmd_low and (content_low == cmd_low or content_low.startswith(cmd_low + " ")):
            return True
        if content and _CLAIMED_PHRASE_RE.search(content):
            return True
        for line in content.splitlines():
            m = _CLAIMED_LINE_RE.search(strip_emoji(line))
            if m and not _is_unclaimed_value(m.group(1)):
                return True

        for emb in msg.get("embeds", []) or []:
            if not isinstance(emb, dict):
                continue
            desc = str(emb.get("description") or "")
            if desc and _CLAIMED_PHRASE_RE.search(desc):
                return True
            for line in desc.splitlines():
                m = _CLAIMED_LINE_RE.search(strip_emoji(line))
                if m and not _is_unclaimed_value(m.group(1)):
                    return True
            for fld in emb.get("fields", []) or []:
                fname = strip_emoji(str(fld.get("name") or "")).strip().lower()
                fval = str(fld.get("value") or "").strip()
                if any(kw in fname for kw in _CLAIMED_FIELD_KEYWORDS):
                    if not _is_unclaimed_value(fval):
                        return True

        for btn in iter_buttons(msg.get("components", [])):
            lbl = strip_emoji(str(btn.get("label") or "")).strip().lower()
            if lbl in ("claimed", "unclaim", "already claimed"):
                return True

    return False


_global_claim_lock = threading.Lock()
_global_claimed_channels: set[str] = set()
_global_in_flight_channels: set[str] = set()


# ── Per-Account Bot Runner ───────────────────────────────────────────────────

class AccountRunner:
    """Independent Discord client runner for one token/account."""

    def __init__(self, account_id: str):
        self.account_id = account_id
        acc = cfg.get_account(account_id)
        self.username: str = acc.get("username", "")
        self.user_id: str = acc.get("user_id", "")
        self.is_running: bool = False
        self.is_connected: bool = False
        self.guilds: list[dict] = []
        self.last_error: str = ""

        self._client: Optional[DiscordLiteClient] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._op_lock = threading.Lock()
        self._claimed_channel_ids: set[str] = set()
        self._in_flight_channels: set[str] = set()
        self._synced_guild_map: dict[str, str] = {}

    def display_name(self) -> str:
        if self.username:
            return f"@{self.username}"
        acc = cfg.get_account(self.account_id)
        if acc.get("username"):
            return f"@{acc['username']}"
        if self.user_id or acc.get("user_id"):
            uid = self.user_id or acc.get("user_id")
            return f"ID {uid}"
        return f"Account {self.account_id[:6]}"

    def sync_state(self):
        if not self._client:
            return
        if self._client.user:
            uname = str(self._client.user.get("username", ""))
            uid = str(self._client.user.get("id", ""))
            if uname and (uname != self.username or uid != self.user_id):
                self.username = uname
                self.user_id = uid
                cfg.update_account_profile(self.account_id, uname, uid)

        guilds = list(self._client.guilds.values())
        if guilds:
            cur_map = {str(g["id"]): str(g.get("name", "")) for g in guilds}
            if cur_map != self._synced_guild_map:
                self._synced_guild_map = cur_map
                self.guilds = [{"id": g["id"], "name": g["name"]} for g in guilds]
                cfg.ensure_servers_batch(self.account_id, self.guilds)

    async def _record_claim_success(
        self,
        channel_id: str,
        channel_name: str,
        guild_id_str: str,
        opener_id: Optional[str],
        server_cfg: dict,
        mode_tag: str = "",
        opener_hint: str = "",
    ):
        guild_name = (self._client.guilds.get(guild_id_str) or {}).get("name", guild_id_str)
        opener_label = opener_hint or opener_id or "Unknown"

        acct_label = self.username or self.display_name()
        suffix = f" [{mode_tag}]" if mode_tag else ""
        log.info(
            f"[{self.display_name()}] CLAIMED #{channel_name} "
            f"in {guild_name} (by {opener_label}){suffix}"
        )
        state.add_claim(
            account_id=self.account_id,
            account_name=acct_label,
            channel_name=channel_name,
            guild_name=guild_name,
            user_name=opener_label,
        )

        channel_url = f"https://discord.com/channels/{guild_id_str}/{channel_id}"
        asyncio.create_task(
            notifier.notify_claim(
                account_name=acct_label,
                channel_name=channel_name,
                guild_name=guild_name,
                opener_name=opener_label,
                channel_url=channel_url,
                claiming_client=self._client,
                fallback_clients=[c for c, _ in get_connected_clients()],
            )
        )

        notif_id = server_cfg.get("notification_channel_id", 0)
        if notif_id and self._client:
            try:
                await self._client.send_channel_message(
                    str(notif_id),
                    f"Auto-claimed **#{channel_name}** ({self.display_name()})\n{channel_url}",
                )
            except Exception:
                pass

    async def _try_claim(
        self,
        channel: dict,
        guild_id_str: str,
        target_message: Optional[dict] = None,
        instant_command: bool = False,
    ) -> bool:
        channel_id = str(channel.get("id", ""))
        channel_name = channel.get("name", channel_id)
        if not channel_id:
            return False

        with _global_claim_lock:
            if (
                channel_id in self._claimed_channel_ids
                or channel_id in self._in_flight_channels
                or channel_id in _global_claimed_channels
                or channel_id in _global_in_flight_channels
            ):
                return False
            self._in_flight_channels.add(channel_id)
            _global_in_flight_channels.add(channel_id)

        try:
            server_cfg = cfg.get_server(self.account_id, guild_id_str)
            if not server_cfg or not server_cfg.get("enabled", False):
                return False

            if not _matches_prefix(channel_name, server_cfg.get("prefixes", [])):
                log.info(f"[{self.display_name()}] Skipped (prefix): #{channel_name}")
                return False

            opener_id = _get_ticket_opener_id(channel)
            tracked_users = server_cfg.get("tracked_users", [])
            tracked_roles = server_cfg.get("tracked_roles", [])

            if opener_id:
                if not _matches_tracked_user(opener_id, tracked_users):
                    log.info(f"[{self.display_name()}] Skipped (user): #{channel_name} by {opener_id}")
                    return False
                if tracked_roles and self._client:
                    opener_roles = await self._client.get_member_roles(guild_id_str, opener_id)
                    if not _matches_tracked_role(opener_roles, tracked_roles):
                        log.info(f"[{self.display_name()}] Skipped (role): #{channel_name} by {opener_id}")
                        return False

            claim_mode = "command" if str(server_cfg.get("claim_mode", "button")).lower() == "command" else "button"
            claim_cmd = str(server_cfg.get("claim_command") or ",c").strip() or ",c"
            min_amount = float(server_cfg.get("min_amount", 0) or 0)
            max_amount = float(server_cfg.get("max_amount", 0) or 0)
            has_range = min_amount > 0 or max_amount > 0

            # Fast pre-check on target_message before any REST call
            if target_message is not None and _is_ticket_already_claimed([target_message], claim_cmd):
                self._claimed_channel_ids.add(channel_id)
                with _global_claim_lock:
                    _global_claimed_channels.add(channel_id)
                log.info(f"[{self.display_name()}] Skipped (already claimed): #{channel_name}")
                return False

            # Fast path: Command mode without amount filter checks recent messages quickly then sends once
            if claim_mode == "command" and instant_command and not has_range:
                try:
                    recent = await self._client.get_channel_messages(channel_id, limit=5, guild_id=guild_id_str)
                except PermissionError:
                    log.warning(f"[{self.display_name()}] No permission to read #{channel_name}")
                    return False
                except Exception:
                    recent = []

                if recent and _is_ticket_already_claimed(recent, claim_cmd):
                    self._claimed_channel_ids.add(channel_id)
                    with _global_claim_lock:
                        _global_claimed_channels.add(channel_id)
                    log.info(f"[{self.display_name()}] Skipped (already claimed): #{channel_name}")
                    return False

                self._claimed_channel_ids.add(channel_id)
                with _global_claim_lock:
                    _global_claimed_channels.add(channel_id)
                status, _ = await self._client.send_channel_message(channel_id, claim_cmd, guild_id=guild_id_str)
                if status == 403:
                    await asyncio.sleep(0.05)
                    status, _ = await self._client.send_channel_message(channel_id, claim_cmd, guild_id=guild_id_str)
                if status not in (200, 201):
                    self._claimed_channel_ids.discard(channel_id)
                    with _global_claim_lock:
                        _global_claimed_channels.discard(channel_id)
                    self.last_error = f"Command {claim_cmd} HTTP {status}"
                    return False
                asyncio.create_task(
                    self._record_claim_success(
                        channel_id, channel_name, guild_id_str, opener_id, server_cfg, mode_tag=claim_cmd
                    )
                )
                return True

            if target_message is not None:
                messages = [target_message]
            else:
                try:
                    messages = await self._client.get_channel_messages(channel_id, limit=15, guild_id=guild_id_str)
                except PermissionError:
                    log.warning(f"[{self.display_name()}] No permission to read #{channel_name}")
                    return False
                except Exception as e:
                    log.error(f"[{self.display_name()}] Error reading #{channel_name}: {e}")
                    return False

            if _is_ticket_already_claimed(messages, claim_cmd):
                self._claimed_channel_ids.add(channel_id)
                with _global_claim_lock:
                    _global_claimed_channels.add(channel_id)
                log.info(f"[{self.display_name()}] Skipped (already claimed): #{channel_name}")
                return False

            if has_range:
                amount = _extract_ticket_amount(messages)
                if amount is None and target_message is not None:
                    try:
                        history = await self._client.get_channel_messages(channel_id, limit=10, guild_id=guild_id_str)
                        if _is_ticket_already_claimed(history, claim_cmd):
                            self._claimed_channel_ids.add(channel_id)
                            with _global_claim_lock:
                                _global_claimed_channels.add(channel_id)
                            log.info(f"[{self.display_name()}] Skipped (already claimed): #{channel_name}")
                            return False
                        amount = _extract_ticket_amount(history)
                    except Exception:
                        pass
                if amount is None:
                    log.info(
                        f"[{self.display_name()}] Skipped (amount not found for range {min_amount}-{max_amount}): #{channel_name}"
                    )
                    return False
                if min_amount > 0 and amount < min_amount:
                    log.info(
                        f"[{self.display_name()}] Skipped (amount {amount} < min {min_amount}): #{channel_name}"
                    )
                    return False
                if max_amount > 0 and amount > max_amount:
                    log.info(
                        f"[{self.display_name()}] Skipped (amount {amount} > max {max_amount}): #{channel_name}"
                    )
                    return False

            if claim_mode == "command":
                self._claimed_channel_ids.add(channel_id)
                with _global_claim_lock:
                    _global_claimed_channels.add(channel_id)
                status, _ = await self._client.send_channel_message(channel_id, claim_cmd, guild_id=guild_id_str)
                if status not in (200, 201):
                    self._claimed_channel_ids.discard(channel_id)
                    with _global_claim_lock:
                        _global_claimed_channels.discard(channel_id)
                    self.last_error = f"Command {claim_cmd} HTTP {status}"
                    return False
                asyncio.create_task(
                    self._record_claim_success(
                        channel_id, channel_name, guild_id_str, opener_id, server_cfg, mode_tag=claim_cmd
                    )
                )
                return True

            for message in messages:
                for btn in iter_buttons(message.get("components", [])):
                    if _is_claim_button(btn):
                        self._claimed_channel_ids.add(channel_id)
                        with _global_claim_lock:
                            _global_claimed_channels.add(channel_id)
                        try:
                            await self._client.click_button(message, btn, guild_id_str)
                            asyncio.create_task(
                                self._record_claim_success(
                                    channel_id, channel_name, guild_id_str, opener_id, server_cfg
                                )
                            )
                            return True
                        except Exception as e:
                            log.error(f"[{self.display_name()}] Failed to click Claim: {e}")
                            self.last_error = str(e)
                            state.notify("error", {"account_id": self.account_id, "message": str(e)})
                            return False
            return False
        finally:
            self._in_flight_channels.discard(channel_id)
            with _global_claim_lock:
                _global_in_flight_channels.discard(channel_id)

    def _run_loop(self, token: str):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        client = DiscordLiteClient(token)
        self._client = client
        self._claimed_channel_ids = set()
        self._in_flight_channels = set()

        @client.on("connect")
        async def on_connect():
            self.is_connected = True
            self.last_error = ""
            self.sync_state()
            log.info(f"[{self.display_name()}] WebSocket connected to Discord")
            state.notify("connected", {"account_id": self.account_id})

        @client.on("ready")
        async def on_ready():
            self.is_connected = True
            self.last_error = ""
            self.sync_state()
            log.info(f"[{self.display_name()}] Logged in — {len(client.guilds)} guilds")
            state.notify("connected", {"account_id": self.account_id})

        @client.on("guild_available")
        async def on_guild_available(guild):
            self.sync_state()
            state.notify("connected", {"account_id": self.account_id})

        @client.on("resumed")
        async def on_resumed():
            self.is_connected = True
            self.last_error = ""
            self.sync_state()
            log.info(f"[{self.display_name()}] Session resumed")
            state.notify("connected", {"account_id": self.account_id})

        @client.on("channel_create")
        async def on_channel_create(channel):
            if channel.get("type") != 0:  # Text channel only
                return
            guild_id_str = str(channel.get("guild_id", ""))
            if not guild_id_str:
                return
            server_cfg = cfg.get_server(self.account_id, guild_id_str)
            if not server_cfg or not server_cfg.get("enabled", False):
                return

            guild_name = (client.guilds.get(guild_id_str) or {}).get("name", guild_id_str)
            log.info(f"[{self.display_name()}] New channel: #{channel.get('name', '')} in {guild_name}")
            is_cmd = str(server_cfg.get("claim_mode", "button")).lower() == "command"
            has_range = float(server_cfg.get("min_amount", 0) or 0) > 0 or float(server_cfg.get("max_amount", 0) or 0) > 0
            if is_cmd and not has_range:
                # Wait briefly so MESSAGE_CREATE handles the ticket embed with 0 extra GETs;
                # only fall back to CHANNEL_CREATE command send if no bot message arrives.
                await asyncio.sleep(0.6)
                ch_id = str(channel.get("id", ""))
                if not ch_id or ch_id in self._claimed_channel_ids or ch_id in self._in_flight_channels:
                    return
                with _global_claim_lock:
                    if ch_id in _global_claimed_channels or ch_id in _global_in_flight_channels:
                        return
                await self._try_claim(channel, guild_id_str, instant_command=True)
                return
            if not is_cmd:
                await asyncio.sleep(cfg.get_delay())
                await self._try_claim(channel, guild_id_str)

        async def _handle_ticket_message(message: dict, is_update: bool = False):
            guild_id_str = str(message.get("guild_id") or "")
            if not guild_id_str:
                return
            channel_id = str(message.get("channel_id", ""))
            if not channel_id:
                return
            if channel_id in self._claimed_channel_ids or channel_id in self._in_flight_channels:
                return
            with _global_claim_lock:
                if channel_id in _global_claimed_channels or channel_id in _global_in_flight_channels:
                    return

            server_cfg = cfg.get_server(self.account_id, guild_id_str)
            if not server_cfg or not server_cfg.get("enabled", False):
                return

            is_cmd = str(server_cfg.get("claim_mode", "button")).lower() == "command"
            if is_cmd:
                author = message.get("author") or {}
                if author and not author.get("bot"):
                    return
                if is_update and not (message.get("embeds") or message.get("content")):
                    return
                if not is_update and not author.get("bot"):
                    return
            else:
                if not is_update:
                    author = message.get("author") or {}
                    if not author.get("bot"):
                        return
                buttons = iter_buttons(message.get("components", []))
                if not any(_is_claim_button(b) for b in buttons):
                    return

            channel = client.channels.get(channel_id) or {"id": channel_id, "name": channel_id, "guild_id": guild_id_str}
            await self._try_claim(channel, guild_id_str, target_message=message)

        @client.on("message")
        async def on_message(message):
            await _handle_ticket_message(message, is_update=False)

        @client.on("message_update")
        async def on_message_update(message):
            await _handle_ticket_message(message, is_update=True)

        @client.on("network_error")
        async def on_network_error(msg: str):
            self.is_connected = False
            self.last_error = msg
            state.notify("disconnected", {"account_id": self.account_id})

        @client.on("disconnect")
        async def on_disconnect():
            self.is_connected = False
            log.info(f"[{self.display_name()}] WebSocket disconnected (auto-reconnecting)")
            state.notify("disconnected", {"account_id": self.account_id})

        try:
            self._loop.run_until_complete(client.start())
        except LoginError:
            self.last_error = "Invalid or expired token"
            log.error(f"[{self.display_name()}] Invalid or expired token")
            state.notify("error", {"account_id": self.account_id, "message": "Invalid or expired token"})
        except Exception as e:
            self.last_error = f"Error: {type(e).__name__}"
            log.error(f"[{self.display_name()}] Error: {type(e).__name__}: {e}")
            state.notify("error", {"account_id": self.account_id, "message": self.last_error})
        finally:
            self.is_running = False
            self.is_connected = False
            self._client = None
            try:
                self._loop.close()
            except Exception:
                pass
            self._loop = None
            state.notify("stopped", {"account_id": self.account_id})

    def start(self):
        prev_thread = None
        with self._op_lock:
            if self.is_running:
                return
            if self._thread is not None and self._thread.is_alive():
                prev_thread = self._thread
        if prev_thread is not None:
            prev_thread.join(timeout=1.5)

        with self._op_lock:
            if self.is_running:
                return
            acc = cfg.get_account(self.account_id)
            token = acc.get("token", "").strip()
            if not token:
                self.last_error = "Missing or corrupted token"
                state.notify("error", {"account_id": self.account_id, "message": self.last_error})
                return

            self.is_running = True
            self.last_error = ""
            state.notify("starting", {"account_id": self.account_id})

            self._thread = threading.Thread(target=self._run_loop, args=(token,), daemon=True)
            self._thread.start()

    def stop(self):
        with self._op_lock:
            if self._client and self._loop and self.is_running:
                try:
                    asyncio.run_coroutine_threadsafe(self._client.close(), self._loop)
                except Exception:
                    pass
            self.is_running = False
            self.is_connected = False
            state.notify("stopped", {"account_id": self.account_id})


# ── Manager Registry ─────────────────────────────────────────────────────────

_runners_lock = threading.Lock()
_runners: dict[str, AccountRunner] = {}


def sync_runners_with_config():
    """Ensure every configured account has a runner and deleted accounts are cleaned up."""
    accounts = cfg.get_accounts()
    valid_ids = {acc["id"] for acc in accounts}
    with _runners_lock:
        for acc in accounts:
            aid = acc["id"]
            if aid not in _runners:
                _runners[aid] = AccountRunner(aid)
        for stale_id in [rid for rid in _runners if rid not in valid_ids]:
            _runners[stale_id].stop()
            del _runners[stale_id]


def get_runner(account_id: str) -> Optional[AccountRunner]:
    sync_runners_with_config()
    with _runners_lock:
        return _runners.get(account_id)


def get_all_runners() -> list[AccountRunner]:
    sync_runners_with_config()
    with _runners_lock:
        return list(_runners.values())


def start_account(account_id: str):
    runner = get_runner(account_id)
    if runner:
        runner.start()


def stop_account(account_id: str):
    runner = get_runner(account_id)
    if runner:
        runner.stop()


def remove_runner(account_id: str):
    with _runners_lock:
        runner = _runners.pop(account_id, None)
        if runner:
            runner.stop()


def start_all():
    for runner in get_all_runners():
        runner.start()


def stop_all():
    for runner in get_all_runners():
        runner.stop()


def sync_all():
    for runner in get_all_runners():
        runner.sync_state()


def is_any_running() -> bool:
    return any(r.is_running for r in get_all_runners())


def get_connected_clients() -> list[tuple]:
    with _runners_lock:
        return [
            (r._client, r._loop)
            for r in _runners.values()
            if r._client and r._loop and r.is_connected
        ]
