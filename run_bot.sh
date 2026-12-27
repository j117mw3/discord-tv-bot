#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
umask 077
[ -f .env ] || { echo "Copy .env.example to .env first." >&2; exit 1; }
chmod 600 .env

if [ ! -d ".venv" ]; then
  echo "[TV Bot] No .venv found. Creating one..."
  python3 -m venv .venv
fi

source .venv/bin/activate

exec python bot.py
