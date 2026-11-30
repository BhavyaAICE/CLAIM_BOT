# Ticket Claimer (`CLAIM_BOT`)

Multi-account Discord ticket auto-claimer with an Apple Liquid Glass UI, vector SVG icons, encrypted local token storage, Android foreground background service, and instant notifications.

Repository: https://github.com/BhavyaAICE/CLAIM_BOT

> **Warning:** Self-bots violate Discord's Terms of Service and can result in account bans. Use at your own risk (an alt account is strongly recommended over your main account).

---

## Features

- **Multi-Account Support**: Add multiple Discord tokens, each identified by `@username` and started/stopped independently.
- **Per-Account Server Config**: Separate server lists, search bar, and `Auto-Claim ON/OFF` toggle for each token.
- **Smart Ticket Filtering**: Filter per server by **Channel Prefix**, **Tracked User IDs**, and **Tracked Role IDs**.
- **Emoji-Safe Instant Claiming**: Zero-C-extension stdlib (`asyncio`/`ssl`/`urllib`) Discord Gateway + REST client strips emojis from button text and locks per-channel to prevent double-clicks.
- **Claim Notifications**: In-app Liquid Glass banner, Windows toast / Android heads-up push notifications, alert sound, Discord Webhook embed, and Discord DM (when using a 2nd account).
- **Security Hardened**: Tokens encrypted locally (`enc:v1:...`), authenticated localhost IPC (`127.0.0.1:50555`), strict HTTPS Discord Webhook validation, and atomic config writes.

---

## Option 1: Download / Build APK via GitHub Actions (Easiest)

This repository includes `.github/workflows/build-apk.yml`:
1. Open https://github.com/BhavyaAICE/CLAIM_BOT/actions
2. Click **Build Android APK** → **Run workflow** (or view the latest completed run from `main`).
3. Download the **`ticket-claimer-apk`** artifact zip and extract the `.apk` file.

---

## Option 2: Build the APK with Google Colab

Open https://colab.research.google.com and run these cells:

**Cell 1 — Install Buildozer & Android build dependencies:**
```bash
!pip install -q buildozer cython==0.29.36 virtualenv
!sudo apt-get update -qq
!sudo apt-get install -y -qq git zip unzip openjdk-17-jdk python3-pip \
    autoconf automake libtool pkg-config zlib1g-dev libncurses5-dev \
    libncursesw5-dev libtinfo6 cmake libffi-dev libssl-dev \
    libsdl2-dev libsdl2-image-dev libsdl2-mixer-dev libsdl2-ttf-dev
```

**Cell 2 — Clone the repository:**
```bash
!git clone https://github.com/BhavyaAICE/CLAIM_BOT.git
%cd CLAIM_BOT
```

**Cell 3 — Build the Debug APK:**
```bash
!buildozer -v android debug
```
*(First build takes ~15–25 minutes while Android SDK/NDK and Python wheels compile for `arm64-v8a`.)*

**Cell 4 — Download the `.apk`:**
```python
import glob
from google.colab import files

apks = glob.glob("bin/*.apk")
print("Built APKs:", apks)
files.download(apks[0])
```

---

## Option 3: Build Locally on WSL2 (Ubuntu on Windows)

```bash
# 1. Install build tools in Ubuntu (WSL2)
sudo apt update
sudo apt install -y git zip unzip openjdk-17-jdk python3-pip \
    autoconf automake libtool pkg-config zlib1g-dev libncurses5-dev \
    libncursesw5-dev libtinfo6 cmake libffi-dev libssl-dev \
    libsdl2-dev libsdl2-image-dev libsdl2-mixer-dev libsdl2-ttf-dev
pip3 install --user buildozer cython==0.29.36
export PATH="$HOME/.local/bin:$PATH"

# 2. Clone into Linux filesystem and build
cd ~
git clone https://github.com/BhavyaAICE/CLAIM_BOT.git
cd CLAIM_BOT
buildozer -v android debug

# 3. Copy APK to Windows Desktop
cp bin/*.apk /mnt/c/Users/$USER/Desktop/
```

---

## Installing & Using on Android

1. Transfer the `.apk` to your Android phone and install it (enable **Install unknown apps** when prompted).
2. Open **Ticket Claimer** and allow **Notifications** (Android 13+).
3. **Disable Battery Optimization** so Android doesn't kill the foreground service:
   - **Stock Android / Pixel:** Settings → Apps → Ticket Claimer → App battery usage → **Unrestricted**
   - **Samsung:** Settings → Apps → Ticket Claimer → Battery → **Unrestricted** (and add to *Never sleeping apps*)
   - **Xiaomi / MIUI / HyperOS:** Settings → Apps → Manage apps → Ticket Claimer → Battery saver → **No restrictions** + enable **Autostart**
4. Inside the app:
   - **Settings → Add Discord Account:** paste one or more Discord user tokens (encrypted locally and auto-labeled with `@username` on connect).
   - **Settings → Claim Notifications:** enable Push/Sound and optionally paste a **Discord Webhook URL** (`https://discord.com/api/webhooks/...`) or a **Discord DM User ID** (when claiming with a 2nd token).
   - **Home:** tap **Start All** or start/stop each `@username` independently.
   - **Servers:** pick an account pill at the top, search for your server, tap **Configure**, toggle **Auto-Claim: ON**, and add your channel prefixes, tracked user IDs, or role IDs.

---

## Running on Desktop (Windows)

```powershell
git clone https://github.com/BhavyaAICE/CLAIM_BOT.git
cd CLAIM_BOT
py -3.11 -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

---

## Project Structure

```text
CLAIM_BOT/
├── .github/workflows/build-apk.yml # Automated Android APK build workflow
├── main.py                         # Kivy Liquid Glass UI & Android service launcher
├── service_ticketbot.py            # Android foreground service + localhost IPC host
├── buildozer.spec                  # Android APK build configuration
├── requirements.txt                # Desktop Python dependencies
├── app/
│   ├── assets/icons/*.svg          # 19 vector SVG icons
│   ├── services/
│   │   ├── discord_lite.py         # Pure-Python stdlib Discord Gateway & REST client
│   │   ├── bot_engine.py           # Multi-account runner, filters, emoji-stripped claimer
│   │   ├── notifier.py             # OS push (Android/Windows), sound, Webhook, Discord DM
│   │   └── service_bridge.py       # Authenticated localhost IPC bridge (127.0.0.1:50555)
│   ├── ui/
│   │   └── liquid_glass.py         # AmbientBackground, GlassCard, GlassButton, GlassPillDock, SvgIcon
│   └── utils/
│       └── config_manager.py       # Encrypted token storage & atomic config persistence
└── README.md
```
