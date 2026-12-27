"""Private bot configuration. Quoted values use JSON escapes, never shell expansion."""
import hashlib
import json
import logging
import os
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if not (_ROOT / ".env").is_file():
    raise SystemExit("Copy .env.example to .env and configure the bot first.")
_values = {}
for number, raw in enumerate((_ROOT / ".env").read_text(encoding="utf-8-sig").splitlines(), 1):
    if not raw.strip() or raw.lstrip().startswith("#"):
        continue
    key, sep, value = raw.partition("=")
    try:
        value = value.strip()
        if not sep or not key.strip().isidentifier():
            raise ValueError
        _values[key.strip()] = json.loads(value) if value.startswith('"') else value
    except ValueError:
        raise RuntimeError(f"Invalid .env entry on line {number}") from None



def setting(name):
    return os.environ.get(name) or _values[name]


for required in ("TV_BOT_TOKEN", "GUILD_ID", "TV_CHANNEL_ID"):
    if not setting(required) or (required != "TV_BOT_TOKEN" and not setting(required).isdigit()):
        raise SystemExit(f"Configure {required} in .env before starting the bot.")


def configured_stream(row):
    # A stable reference keeps saved additions and reordering independent of .env.
    if not isinstance(row, dict) or not isinstance(row.get("url"), str):
        return row
    ref = hashlib.sha256(row["url"].encode()).hexdigest()[:12].upper()
    key = "TV_STREAM_" + ref
    return dict(row, url=setting(key)) if key in _values else row


if os.name == "posix":
    for name in ("TV_SHOWS_PATH", "SPOTIFY_BROWSER", "SPOTIFY_FIREFOX_PROFILE",
                 "LIBGL_DRI3_DISABLE", "VLC_LINUX_VOUT", "VLC_LINUX_DISABLE_DIRECT_RENDERING"):
        os.environ[name] = os.path.expanduser(setting(name))
    prefix = os.path.expanduser(setting("TV_EXTRA_BIN"))
    paths = os.environ.get("PATH", "").split(os.pathsep)
    paths.insert(1 if paths and Path(paths[0]).parent == _ROOT / ".venv" else 0, prefix)
    os.environ["PATH"] = os.pathsep.join(paths)
os.environ["GOONFLIX_GF3_ENABLED"] = setting("GOONFLIX_GF3_ENABLED")

# Scrub configured secrets, links, identities and paths before handlers format messages.
_private = sorted({setting(k) for k in _values if len(setting(k)) >= 6}, key=len, reverse=True)
_factory = logging.getLogRecordFactory()


def _private_record(*args, **kwargs):
    record = _factory(*args, **kwargs)
    message = record.getMessage()
    for value in _private:
        message = message.replace(value, "[private]")
    record.msg, record.args = message, ()
    return record


logging.setLogRecordFactory(_private_record)
