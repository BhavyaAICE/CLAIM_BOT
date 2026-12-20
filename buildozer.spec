[app]
title = Ticket Claimer
package.name = ticketclaimer
package.domain = org.ticketclaimer
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,json,svg
source.exclude_dirs = tests,bin,.venv,__pycache__,.git,.buildozer
source.exclude_patterns = *.pyc,*.log,*.tmp,*.bak,app/config.json,app/.device.key,app/.ipc_token
version = 1.0.0

# Main entry point
entrypoint = main.py

# Pure-Python dependencies (pinned where PyPI publishes Android/native wheels)
requirements = python3,kivy,pillow,certifi,charset_normalizer==2.1.1

# Android settings
android.permissions = INTERNET,ACCESS_NETWORK_STATE,FOREGROUND_SERVICE,WAKE_LOCK,REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,RECEIVE_BOOT_COMPLETED,POST_NOTIFICATIONS
android.api = 33
android.minapi = 24
android.ndk = 25b
android.accept_sdk_license = True
android.skip_update = True

# Foreground service to keep bot alive
services = Ticketbot:service_ticketbot.py:foreground

# App settings
orientation = portrait
fullscreen = 0

# Build settings
android.archs = arm64-v8a
android.release_artifact = apk

# Logging
log_level = 2

[buildozer]
log_level = 2
warn_on_root = 1
