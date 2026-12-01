"""
Android Foreground Service for Ticket Claimer.
Runs the multi-account bot engine + localhost IPC bridge so the bot
keeps claiming tickets even when the UI is minimized or swiped away.
Registered in buildozer.spec as 'Ticketbot:service_ticketbot.py:foreground'.
"""

import logging
import os
import sys
import threading

logging.getLogger().setLevel(logging.WARNING)
for _noisy in ("asyncio", "PIL", "aiohttp"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# Fix path for service context
service_dir = os.path.dirname(os.path.abspath(__file__))
if service_dir not in sys.path:
    sys.path.insert(0, service_dir)

from app.services import bot_engine, service_bridge
from app.utils import config_manager as cfg

_stop_event = threading.Event()
_shutdown_lock = threading.Lock()
_shutdown_timer: "threading.Timer | None" = None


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


def cancel_stop_foreground_service():
    """Cancel a pending shutdown if user tapped Start right after Stop."""
    global _shutdown_timer
    with _shutdown_lock:
        if _shutdown_timer is not None:
            _shutdown_timer.cancel()
            _shutdown_timer = None
    service_bridge.set_server_shutting_down(False)
    start_foreground()


def stop_foreground_service():
    """Remove foreground notification at once and stop service after a brief grace window."""
    global _shutdown_timer
    try:
        from jnius import autoclass  # type: ignore
        PythonService = autoclass("org.kivy.android.PythonService")
        service = PythonService.mService
        if service:
            service.setAutoRestartService(False)
            service.stopForeground(True)
    except Exception as e:
        print(f"Immediate stopForeground error: {e}")

    def _shutdown():
        global _shutdown_timer
        with _shutdown_lock:
            _shutdown_timer = None
        if bot_engine.is_any_running():
            return
        service_bridge.set_server_shutting_down(True)
        try:
            service_bridge.stop_server()
        except Exception:
            pass
        try:
            from jnius import autoclass  # type: ignore
            PythonService = autoclass("org.kivy.android.PythonService")
            service = PythonService.mService
            if service:
                service.setAutoRestartService(False)
                service.stopForeground(True)
                service.stopSelf()
        except Exception as e:
            print(f"Stop foreground service error: {e}")
        _stop_event.set()

    with _shutdown_lock:
        if _shutdown_timer is not None:
            _shutdown_timer.cancel()
        _shutdown_timer = threading.Timer(1.5, _shutdown)
        _shutdown_timer.start()


if __name__ == "__main__":
    arg = os.environ.get("PYTHON_SERVICE_ARGUMENT", "").strip()
    try:
        cfg.load()
    except Exception as e:
        print(f"Service config load error: {e}")

    if arg == "stop" or (not arg and not cfg.get_monitoring_active()):
        try:
            from jnius import autoclass  # type: ignore
            PythonService = autoclass("org.kivy.android.PythonService")
            service = PythonService.mService
            if service:
                service.setAutoRestartService(False)
                service.stopForeground(True)
                service.stopSelf()
        except Exception:
            pass
        sys.exit(0)

    start_foreground()
    service_bridge.set_service_lifecycle(cancel_stop_foreground_service, stop_foreground_service)
    service_bridge.start_server()
    try:
        if arg.startswith("start:"):
            target_id = arg.split(":", 1)[1].strip()
            if target_id:
                bot_engine.start_account(target_id)
        else:
            bot_engine.start_all()
    except Exception as e:
        print(f"Service bot start error: {e}")

    while not _stop_event.wait(30):
        pass
