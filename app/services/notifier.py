"""
Notification Service — alerts the user when a ticket is claimed.
Supports:
  1. In-app Liquid Glass banner callback
  2. Native OS push notification (Windows Toast / Android Heads-Up Notification)
  3. Alert sound
  4. Discord Webhook embed (recommended for instant Discord push on phone)
  5. Discord DM to a configured User ID (works when claiming with another account)
"""

import asyncio
import json
import logging
import os
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from typing import Callable, Optional

import certifi

from app.utils import config_manager as cfg

log = logging.getLogger("notifier")
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S"))
    log.addHandler(_h)
log.propagate = False

_in_app_callbacks: list[Callable[[str, str], None]] = []
_android_notif_counter = 100


def register_in_app_callback(fn: Callable[[str, str], None]):
    if fn not in _in_app_callbacks:
        _in_app_callbacks.append(fn)


def _emit_in_app(title: str, body: str):
    for fn in list(_in_app_callbacks):
        try:
            fn(title, body)
        except Exception:
            pass


def _play_sound():
    try:
        if sys.platform.startswith("win"):
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass


def _send_windows_toast(title: str, body: str):
    """Show a non-blocking Windows 10/11 toast via PowerShell using env vars (no shell interpolation)."""
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        "$t = [System.Security.SecurityElement]::Escape($env:TC_TOAST_TITLE); "
        "$b = [System.Security.SecurityElement]::Escape($env:TC_TOAST_BODY); "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$xml.LoadXml(\"<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual></toast>\"); "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)"
    )
    env = os.environ.copy()
    env["TC_TOAST_TITLE"] = str(title)[:200]
    env["TC_TOAST_BODY"] = str(body)[:400]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        creationflags=creationflags,
    )


def _send_android_notification(title: str, body: str, sound_enabled: bool = True):
    """Post a high-priority heads-up notification on Android."""
    global _android_notif_counter
    try:
        from jnius import autoclass  # type: ignore

        PythonActivity = autoclass("org.kivy.android.PythonActivity")
        PythonService = autoclass("org.kivy.android.PythonService")
        context = PythonActivity.mActivity or PythonService.mService
        if not context:
            return

        Context = autoclass("android.content.Context")
        NotifChannel = autoclass("android.app.NotificationChannel")
        NotifManager = autoclass("android.app.NotificationManager")
        NotifBuilder = autoclass("android.app.Notification$Builder")
        Drawable = autoclass("android.R$drawable")

        channel_id = "ticket_claimed_alerts"
        nm = context.getSystemService(Context.NOTIFICATION_SERVICE)
        channel = NotifChannel(channel_id, "Claimed Ticket Alerts", NotifManager.IMPORTANCE_HIGH)
        channel.enableVibration(True)
        nm.createNotificationChannel(channel)

        builder = (
            NotifBuilder(context, channel_id)
            .setContentTitle(title)
            .setContentText(body)
            .setSmallIcon(Drawable.ic_dialog_info)
            .setAutoCancel(True)
        )
        if sound_enabled:
            RingtoneManager = autoclass("android.media.RingtoneManager")
            sound_uri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
            builder.setSound(sound_uri)

        _android_notif_counter += 1
        nm.notify(_android_notif_counter, builder.build())
    except Exception as e:
        log.warning(f"Android notification failed: {e}")


def _send_os_notification(title: str, body: str, sound_enabled: bool):
    try:
        from kivy.utils import platform as kivy_platform
        if kivy_platform == "android":
            _send_android_notification(title, body, sound_enabled=sound_enabled)
            return
    except Exception:
        pass

    if sys.platform.startswith("win"):
        try:
            _send_windows_toast(title, body)
        except Exception as e:
            log.warning(f"Windows toast failed: {e}")

    if sound_enabled:
        _play_sound()


def _post_webhook_sync(webhook_url: str, payload: dict) -> int:
    ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (TicketClaimer, 1.0)",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8, context=ssl_ctx) as resp:
            return getattr(resp, "status", 204)
    except urllib.error.HTTPError as err:
        return err.code


async def send_webhook(webhook_url: str, title: str, description: str, url: str = ""):
    """Post an embedded claim alert to a validated Discord HTTPS Webhook URL."""
    if not webhook_url or not cfg.is_valid_discord_webhook(webhook_url):
        if webhook_url:
            log.warning("Blocked invalid or non-Discord webhook URL.")
        return
    payload = {
        "username": "Ticket Claimer",
        "embeds": [
            {
                "title": title[:256],
                "description": description[:2000],
                "url": url or None,
                "color": 0x34D399,
            }
        ],
    }
    try:
        status = await asyncio.to_thread(_post_webhook_sync, webhook_url, payload)
        if status >= 400:
            log.warning(f"Webhook returned HTTP {status}")
    except (urllib.error.URLError, OSError) as e:
        log.warning(f"Webhook network error: {type(e).__name__}")
    except Exception as e:
        log.warning(f"Webhook failed: {type(e).__name__}")


async def send_discord_dm(client, target_user_id: str, message_text: str):
    """Send a DM to a target Discord user ID using a connected DiscordLiteClient."""
    if not client or not target_user_id:
        return
    uid_str = target_user_id.strip()
    if not uid_str.isdigit():
        log.warning(f"Invalid Discord DM User ID: {target_user_id}")
        return

    own_id = str((client.user or {}).get("id", ""))
    if own_id and own_id == uid_str:
        log.info("Skipping self-DM (Discord blocks accounts from DMing themselves; use a Webhook or second account).")
        return

    try:
        await client.send_dm(uid_str, message_text)
    except Exception as e:
        log.warning(f"Failed to send Discord DM to {uid_str}: {e}")


async def notify_claim(
    account_name: str,
    channel_name: str,
    guild_name: str,
    opener_name: str,
    channel_url: str = "",
    claiming_client=None,
    fallback_clients: Optional[list] = None,
):
    """Dispatch notifications across all enabled channels after a ticket claim."""
    settings = cfg.get_notification_settings()
    title = f"Ticket Claimed: #{channel_name}"
    short_body = f"{guild_name}  |  @{account_name}"
    if opener_name and opener_name != "Unknown":
        short_body += f"  |  by {opener_name}"

    # 1. In-app banner
    _emit_in_app(title, short_body)

    # 2. OS push notification & sound (run off event loop)
    if settings.get("push_enabled", True):
        sound_on = settings.get("sound_enabled", True)
        threading.Thread(
            target=_send_os_notification,
            args=(title, short_body, sound_on),
            daemon=True,
        ).start()
    elif settings.get("sound_enabled", True):
        threading.Thread(target=_play_sound, daemon=True).start()

    # 3. Discord Webhook
    webhook_url = settings.get("discord_webhook_url", "").strip()
    if webhook_url:
        desc = (
            f"**Channel:** #{channel_name}\n"
            f"**Server:** {guild_name}\n"
            f"**Claimed by:** @{account_name}\n"
            f"**Opened by:** {opener_name}"
        )
        if channel_url:
            desc += f"\n[Open Ticket]({channel_url})"
        await send_webhook(webhook_url, f"Ticket Auto-Claimed", desc, url=channel_url)

    # 4. Discord DM to target User ID
    dm_uid = settings.get("discord_dm_user_id", "").strip()
    if dm_uid:
        candidates = []
        if claiming_client:
            candidates.append(claiming_client)
        if fallback_clients:
            candidates.extend(c for c in fallback_clients if c and c is not claiming_client)

        sender_client = None
        for c in candidates:
            own_id = str((c.user or {}).get("id", ""))
            if own_id and own_id != dm_uid:
                sender_client = c
                break

        if sender_client:
            dm_text = (
                f"**Ticket Auto-Claimed** by **@{account_name}**\n"
                f"**Channel:** #{channel_name} in **{guild_name}** (opened by {opener_name})\n"
                f"{channel_url}"
            ).strip()
            await send_discord_dm(sender_client, dm_uid, dm_text)
        else:
            log.info("Discord DM skipped: target User ID matches the only connected account (use Webhook or a second token).")


def send_test_notification(clients: Optional[list] = None):
    """Trigger a test notification across OS push, sound, in-app banner, webhook, and DM."""
    settings = cfg.get_notification_settings()
    title = "Test Alert: #ticket-demo-0001"
    body = "Design Aura  |  Notifications are active!"

    _emit_in_app(title, body)

    if settings.get("push_enabled", True):
        threading.Thread(
            target=_send_os_notification,
            args=(title, body, settings.get("sound_enabled", True)),
            daemon=True,
        ).start()
    elif settings.get("sound_enabled", True):
        threading.Thread(target=_play_sound, daemon=True).start()

    webhook_url = settings.get("discord_webhook_url", "").strip()
    dm_uid = settings.get("discord_dm_user_id", "").strip()

    if webhook_url:
        import asyncio
        threading.Thread(
            target=lambda: asyncio.run(
                send_webhook(
                    webhook_url,
                    "Ticket Claimer — Test Alert",
                    "Your Discord webhook notifications are working!",
                )
            ),
            daemon=True,
        ).start()

    if dm_uid and clients:
        for c, loop in clients:
            own_id = str(((c.user if c else None) or {}).get("id", ""))
            if c and own_id and own_id != dm_uid and loop:
                import asyncio
                asyncio.run_coroutine_threadsafe(
                    send_discord_dm(c, dm_uid, "**Ticket Claimer Test:** DM notifications are working!"),
                    loop,
                )
                break
