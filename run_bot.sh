#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

# Linux defaults. You can override any of these before launching.
export TV_SHOWS_PATH="${TV_SHOWS_PATH:-$HOME/Videos}"
export SPOTIFY_BROWSER="${SPOTIFY_BROWSER:-/usr/bin/firefox}"
export SPOTIFY_FIREFOX_PROFILE="${SPOTIFY_FIREFOX_PROFILE:-$PWD/spotify_firefox_profile}"

# Linux VLC cleanup: avoid DRI3/EGL/VA-API probing on mini PCs with weak/missing GPU acceleration.
# Default uses software decoding + simple X11 video output. Set VLC_LINUX_VOUT=auto to undo.
export LIBGL_DRI3_DISABLE="${LIBGL_DRI3_DISABLE:-1}"
export VLC_LINUX_VOUT="${VLC_LINUX_VOUT:-xcb_x11}"
export VLC_LINUX_DISABLE_DIRECT_RENDERING="${VLC_LINUX_DISABLE_DIRECT_RENDERING:-1}"
# Set TV_BOT_TOKEN in the environment before running this script.

export TV_CHANNEL_ID="${TV_CHANNEL_ID:-}"


export PATH="$HOME/.deno/bin:$PATH"

if [ -z "${TV_BOT_TOKEN:-}" ]; then
  echo "[TV Bot] ERROR: TV_BOT_TOKEN is not set."
  echo "Set TV_BOT_TOKEN in the environment before running this script."
  exit 1
fi

if [ -z "${TV_CHANNEL_ID:-}" ]; then
  echo "[TV Bot] ERROR: TV_CHANNEL_ID is not set."
  echo "Export the numeric Discord channel ID before running the bot."
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "[TV Bot] No .venv found. Creating one..."
  python3 -m venv .venv
fi

source .venv/bin/activate

echo "[TV Bot] Shows path: $TV_SHOWS_PATH"
echo "[TV Bot] Spotify browser: $SPOTIFY_BROWSER"
echo "[TV Bot] Starting..."
python bot.py
