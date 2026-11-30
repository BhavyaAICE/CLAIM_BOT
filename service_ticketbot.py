"""
Android Foreground Service for Ticket Claimer.
Runs the multi-account bot engine + localhost IPC bridge so the bot
keeps claiming tickets even when the UI is minimized or swiped away.
Registered in buildozer.spec as 'Ticketbot:service_ticketbot.py:foreground'.
"""

import logging
import os
import sys
import time

logging.getLogger().setLevel(logging.WARNING)
for _noisy in ("asyncio", "PIL", "aiohttp"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# Fix path for service context
service_dir = os.path.dirname(os.path.abspath(__file__))
if service_dir not in sys.path:
    sys.path.insert(0, service_dir)

from app.services import bot_engine, service_bridge
from app.utils import config_manager as cfg


def start_foreground():
    """Promote Android service to foreground with persistent notification + auto-restart."""
    try:
        from jnius import autoclass  # type: ignore

        PythonService = autoclass("org.kivy.android.PythonService")
        service = PythonService.mService
        if not service:
            return

        service.setAutoRestartService(True)
        Context = autoclass("android.content.Context")
        NotifChannel = autoclass("android.app.NotificationChannel")
        NotifManager = autoclass("android.app.NotificationManager")
        NotifBuilder = autoclass("android.app.Notification$Builder")

        channel_id = "ticket_claimer_service"
        channel = NotifChannel(
            channel_id,
            "Ticket Claimer Service",
            NotifManager.IMPORTANCE_LOW,
        )
        nm = service.getSystemService(Context.NOTIFICATION_SERVICE)
        nm.createNotificationChannel(channel)

        notification = (
            NotifBuilder(service, channel_id)
            .setContentTitle("Ticket Claimer")
            .setContentText("Monitoring Discord tickets in background")
            .setSmallIcon(autoclass("android.R$drawable").ic_dialog_info)
            .setOngoing(True)
            .build()
        )
        service.startForeground(1, notification)
    except Exception as e:
        print(f"Foreground service error: {e}")


if __name__ == "__main__":
    start_foreground()
    try:
        cfg.load()
    except Exception as e:
        print(f"Service config load error: {e}")
    service_bridge.start_server()
    try:
        bot_engine.start_all()
    except Exception as e:
        print(f"Service bot start error: {e}")

    while True:
        time.sleep(30)
