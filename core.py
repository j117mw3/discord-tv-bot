from __future__ import annotations
import asyncio
import contextlib
import json
import inspect
import logging
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import time
import unicodedata
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypeAlias
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse

import discord
import vlc

import gf2_media
import gf3_show
import intro_local_policy
import rumble_media
import tv_settings
from tv_audio import StreamGain
from tv_overlays import source_for, youtube_id
from tv_subtitles import Subtitles
from dataclasses import asdict
import platform_runtime
import online_catalog
import audio_tracks
from retained_stream import RetainedStream
try:
    import introdb as introdb_tools
except Exception:
    introdb_tools = None
from yt import features as youtube_features
from yt import yt_core as yt_tools
from sptfy import sptfy_core as spotify_tools

PanelUpdateCallback: TypeAlias = Callable[[], Awaitable[None]]
PanelRepostCallback: TypeAlias = Callable[[discord.abc.Messageable], Awaitable[None]]
GetTVChannelCallback: TypeAlias = Callable[[], Awaitable[discord.abc.Messageable]]

on_update_panel: Optional[PanelUpdateCallback] = None
on_repost_panel: Optional[PanelRepostCallback] = None
on_get_tv_channel: Optional[GetTVChannelCallback] = None


async def _update_panel_safe() -> None:
    if on_update_panel is not None:
        await on_update_panel()


async def _repost_panel_safe(channel) -> None:
    if on_repost_panel is not None:
        await on_repost_panel(channel)


async def _get_tv_channel_safe():
    if on_get_tv_channel is None:
        raise RuntimeError("on_get_tv_channel callback has not been wired by bot.py")
    return await on_get_tv_channel()


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("tv_bot")


_JSON_LOCKS_GUARD = threading.Lock()
_JSON_LOCKS: Dict[str, threading.RLock] = {}


def _json_lock_for(path: str | Path) -> threading.RLock:
    """Return one re-entrant lock per JSON file inside this process."""
    key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _JSON_LOCKS_GUARD:
        lock = _JSON_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _JSON_LOCKS[key] = lock
        return lock


def _read_json_file(path: str | Path, default: Any) -> Any:
    """Read JSON, falling back to the last valid backup when possible."""
    target = Path(path)
    backup = target.with_name(target.name + ".bak")
    lock = _json_lock_for(target)

    with lock:
        try:
            with open(target, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("Could not read JSON file '%s': %s", target, e)

        try:
            with open(backup, encoding="utf-8") as f:
                data = json.load(f)
            log.warning("Recovered JSON data for '%s' from backup '%s'", target, backup)
            return data
        except FileNotFoundError:
            return default
        except Exception as e:
            log.warning("Could not read JSON backup '%s': %s", backup, e)
            return default


def _atomic_write_json(path: str | Path, data: Any, *, indent: int = 2) -> None:
    """Write JSON atomically with a process-local lock and last-good backup."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(target.name + ".bak")
    unique = f"{os.getpid()}.{threading.get_ident()}.{time.time_ns()}"
    temp = target.with_name(f".{target.name}.{unique}.tmp")
    backup_temp = target.with_name(f".{target.name}.{unique}.bak.tmp")
    lock = _json_lock_for(target)

    with lock:
        try:
            with open(temp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, indent=indent, ensure_ascii=False)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass

            if target.exists():
                try:
                    with open(target, encoding="utf-8") as existing:
                        json.load(existing)
                    shutil.copy2(target, backup_temp)
                    os.replace(backup_temp, backup)
                except Exception:
                    # Do not overwrite a known-good backup with corrupt data.
                    pass

            os.replace(temp, target)
        finally:
            for leftover in (temp, backup_temp):
                try:
                    if leftover.exists():
                        leftover.unlink()
                except Exception:
                    pass


def _log_background_result(future: Any, label: str) -> None:
    try:
        future.result()
    except asyncio.CancelledError:
        return
    except Exception as e:
        # run_coroutine_threadsafe uses concurrent.futures.CancelledError.
        if e.__class__.__name__ == "CancelledError":
            return
        log.error(
            "Background task '%s' failed: %s",
            label,
            e,
            exc_info=(type(e), e, e.__traceback__),
        )


def is_youtube_auth_error(value: Any) -> bool:
    """Public YouTube auth/bot-check classifier used by startup restore."""
    try:
        checker = getattr(yt_tools, "is_youtube_auth_error", None)
        if callable(checker):
            return bool(checker(value))
    except Exception:
        pass

    text = str(value or "").lower()
    return (
        "sign in to confirm" in text
        or "not a bot" in text
        or "cookies-from-browser" in text
        or "use --cookies" in text
        or "authentication" in text
        or "po token" in text
    )


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


TV_LIBRARY_ROOTS = platform_runtime.get_tv_library_roots()
TV_SHOWS_PATH = TV_LIBRARY_ROOTS[0]["path"] if TV_LIBRARY_ROOTS else platform_runtime.get_default_shows_path()
SPOTIFY_BROWSER_LABEL = platform_runtime.SPOTIFY_BROWSER_LABEL
BOT_TOKEN = os.getenv("TV_BOT_TOKEN", "")
GUILD_ID = int(os.getenv("TV_GUILD_ID", "").strip() or 0)
TV_CHANNEL_ID = int(os.getenv("TV_CHANNEL_ID", "").strip() or 0)

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".wmv", ".flv", ".webm"}
EPISODES_PER_PAGE = 25
SHOWS_PER_PAGE = 25
STATE_FILE = "tv_state.json"
SETTINGS_FILE = "tv_settings.json"
SHOW_BOOKMARKS_FILE = "tv_show_bookmarks.json"
STREAMS_FILE = "Streams.json"
SUGGESTIONS_FILE = "suggestions.json"
HISTORY_FILE = "watch_history.json"
QUEUE_FILE = "tv_queue.json"
WATCHDOG_INTERVAL = 5
LIBRARY_AUTO_REFRESH_ENABLED = _env_flag("TV_LIBRARY_AUTO_REFRESH", True)
LIBRARY_AUTO_REFRESH_SECONDS = max(10.0, _env_float("TV_LIBRARY_AUTO_REFRESH_SECONDS", 300.0))
FULLSCREEN_DELAY = 2.5
PANEL_REFRESH_DELAY = 0.5
PROGRESS_BAR_SIZE = 18
SEEK_SECONDS = 15
POSITION_MIN_RESTORE_MS = 5_000
POSITION_END_MARGIN_MS = 10_000
POSITION_SAVE_INTERVAL = 10.0
# Keep the bot's intended VLC volume as the source of truth.
# Some libVLC/PulseAudio setups can briefly report or apply a lower volume during
# media changes; the guard below re-applies the intended value instead of saving
# the transient dip as the new volume.
VLC_DEFAULT_VOLUME = 70
VOLUME_REAPPLY_INTERVAL = 2.0
PANEL_PROGRESS_UPDATE_INTERVAL = 5.0
HISTORY_MAX_DISK = 200
HISTORY_DISPLAY = 10
HISTORY_ITEMS_PER_PAGE = 5
NAV_GUARD_SECONDS = 6
VLC_END_GRACE_SECONDS = 1.0
YOUTUBE_BACKWARD_SEEK_TIMEOUT_SECONDS = 30.0
STREAM_END_IGNORE_SECONDS = 4.0
STREAM_STARTUP_WATCHDOG_SECONDS = 18.0
YOUTUBE_STARTUP_RETRY_MAX = 1
STREAM_END_MIN_PROGRESS_MS = 3_000
# Local-show VLC recovery is deliberately bounded. A failed episode gets one
# retry, then the bot moves on. This keeps a bad/missing file from freezing the
# channel without restoring the old recursive error -> skip -> error loop.
LOCAL_PLAYBACK_ERROR_MAX_RETRIES = max(0, int(_env_float("TV_LOCAL_ERROR_MAX_RETRIES", 1)))
LOCAL_PLAYBACK_ERROR_RETRY_DELAY_SECONDS = max(0.25, _env_float("TV_LOCAL_ERROR_RETRY_DELAY_SECONDS", 2.0))
LOCAL_PLAYBACK_ERROR_SKIP_DELAY_SECONDS = max(0.0, _env_float("TV_LOCAL_ERROR_SKIP_DELAY_SECONDS", 1.0))
LOCAL_PLAYBACK_ERROR_MEMORY_SECONDS = max(60.0, _env_float("TV_LOCAL_ERROR_MEMORY_SECONDS", 1800.0))
LOCAL_PLAYBACK_ERROR_STABLE_RESET_SECONDS = max(5.0, _env_float("TV_LOCAL_ERROR_STABLE_RESET_SECONDS", 30.0))
PANEL_EMBED_TITLE_PREFIX = "📺"
SHUFFLE_OFF = "off"
SHUFFLE_EPISODES = "episodes"
SHUFFLE_SHOWS = "shows"
VALID_SHUFFLE_MODES = {SHUFFLE_OFF, SHUFFLE_EPISODES, SHUFFLE_SHOWS}
PANEL_HIDDEN = False
MEDIA_KIND_SHOW = "show"
MEDIA_KIND_STREAM = "stream"
STREAM_SOURCE_DIRECT = "direct"
STREAM_SOURCE_YOUTUBE = "youtube"
STREAM_SOURCE_SPOTIFY = "spotify"
USER_STREAMS_CATEGORY = "Submitted Stream"
YOUTUBE_PLAYLISTS_CATEGORY = "YT-Playlists"
STREAM_TITLE_PANEL_LIMIT = 38
STREAM_LOADING_TITLE = "Loading Stream"
SPOTIFY_LOAD_BUFFER_SECONDS = 7
PLAYLIST_QUEUE_AHEAD = 2
YOUTUBE_PLAYLIST_CHUNK_SIZE = 2
# YouTube playlists should only keep the current item plus one future item.
# This keeps playlist metadata fetches small and prevents yt-dlp from being
# kicked off for a pile of queued videos at once.
YOUTUBE_PLAYLIST_QUEUE_AHEAD = 1
YOUTUBE_PLAYLIST_INITIAL_WINDOW = YOUTUBE_PLAYLIST_CHUNK_SIZE
YOUTUBE_QUEUE_PREFETCH_SPACING_SECONDS = 15.0
YOUTUBE_PLAYLIST_PREFETCH_DELAY_SECONDS = 60.0
YOUTUBE_PREFETCH_AUTH_COOLDOWN_SECONDS = 300.0
# Hard safety switch: YouTube playable URL prefetch is disabled by default.
# yt-dlp should only run for the current video when playback actually needs it.
# This prevents hidden background resolves from tripping YouTube bot/cookie checks.
YOUTUBE_BACKGROUND_PREFETCH_ENABLED = False
SPOTIFY_COLLECTION_QUEUE_AHEAD = PLAYLIST_QUEUE_AHEAD
SPOTIFY_COLLECTION_INITIAL_WINDOW = SPOTIFY_COLLECTION_QUEUE_AHEAD + 1
spotify_tools.set_lyrics_buffer(SPOTIFY_LOAD_BUFFER_SECONDS) 
KARAOKE_ENABLED = True                         # <-- NEW: turn lyrics on/off

# TheIntroDB auto-skip settings. These are deliberately show-only. Streams,
# YouTube, and Spotify never enter the skip monitor.
INTRODB_SKIP_ENABLED = _env_flag("TV_INTRODB_ENABLED", True)
INTRODB_SKIP_INTROS = _env_flag("TV_INTRODB_SKIP_INTROS", True)
INTRODB_SKIP_OUTROS = _env_flag("TV_INTRODB_SKIP_OUTROS", True)
INTRODB_SKIP_RECAPS = _env_flag("TV_INTRODB_SKIP_RECAPS", False)
INTRODB_SKIP_PREVIEWS = _env_flag("TV_INTRODB_SKIP_PREVIEWS", False)
INTRODB_POLL_INTERVAL = max(0.25, _env_float("TV_INTRODB_POLL_SECONDS", 1.0))
INTRODB_SEEK_PAST_MS = max(0, int(_env_float("TV_INTRODB_SEEK_PAST_MS", 500)))
INTRODB_MIN_SEGMENT_MS = max(1000, int(_env_float("TV_INTRODB_MIN_SEGMENT_MS", 1500)))

ARTWORK_NAMES = [
    "poster.jpg", "poster.png", "folder.jpg", "folder.png",
    "banner.jpg", "banner.png", "fanart.jpg", "fanart.png",
    "show.jpg", "show.png",
]
IGNORED_EXTENSIONS = {
    # subtitles / metadata / artwork
    ".srt", ".sub", ".ass", ".ssa", ".vtt", ".idx", ".sup",
    ".pgs", ".usf", ".smi", ".mpl", ".dks",
    ".nfo", ".xml", ".txt", ".jpg", ".jpeg", ".png", ".gif",
    ".tbn", ".webp", ".bmp", ".ico", ".svg",
    # OS/app junk and downloader leftovers
    ".db", ".ini", ".sfv", ".md5", ".nzb", ".tmp", ".dat",
    ".part", ".!ut", ".torrent", ".url", ".lnk", ".webloc",
    # archives/doc files that should never become episodes
    ".zip", ".rar", ".7z", ".pdf", ".html", ".htm", ".json",
}
IGNORED_FILE_PREFIXES = ("._", "~$", ".~")
IGNORED_DIRECTORY_NAMES = {
    "__macosx", ".appledouble", ".ds_store", "@eadir", "@recycle",
    "#recycle", "$recycle.bin", "recycle", "recycler", "recycle.bin",
    "system volume information", ".trash", ".trashes", ".spotlight-v100",
    ".temporaryitems", "lost+found",
}
GENERIC_CONTAINER_FOLDER_NAMES = {
    "new folder", "shows", "show", "tv", "tv shows", "tv series",
    "series", "videos", "video", "media", "anime", "cartoons",
}
TRIGGER_LABELS: Dict[str, str] = {
    "selected": "picked",
    "skipped": "skipped to",
    "prev": "went back to",
    "auto:ended": "auto-played",
    "auto:shuffle": "shuffled to",
    "auto:queue": "from queue",
    "auto:error": "recovered from playback error",
    "restore": "restored",
    "history:selected": "picked from history",
    "stream:selected": "played stream",
    "stream:history": "replayed stream from history",
}

def _natural_key(name: str) -> List[object]:
    return [
        int(c) if c.isdigit() else c.lower()
        for c in re.split(r"(\d+)", name)
    ]


def get_show_folders(show_name: str) -> List[Path]:
    folders = show_folders_cache.get(show_name, [])
    if folders:
        return list(folders)

    fallback = Path(TV_SHOWS_PATH) / show_name
    return [fallback] if fallback.exists() else []


def find_show_art(show_name: str) -> Optional[Path]:
    for folder in get_show_folders(show_name):
        for name in ARTWORK_NAMES:
            candidate = folder / name
            if candidate.exists():
                return candidate
    return None


def save_state(player: "TVPlayer") -> None:
    if episode := player.get_started_local_episode():
        player.last_local_episode = (episode[0], str(episode[1]))
    pos_ms = max(0, player.get_time_ms())
    state = {
        "gf3_show": ({"gf3_token": player.gf3_session.token, "stream_name": player.gf3_session.title,
                      "sequence": player.gf3_session.sequence, "stale": player.gf3_session.stale}
                     if player.gf3_session else None),
        "online_episode": player.current_online_episode,
        "resume_online_episode": player.resume_online_episode,
        "online_continuation_paused": player.online_continuation_paused,
        "media_kind": player.current_media_kind,
        "last_local_episode": player.last_local_episode,
        "show": player.current_show,
        "episode": player.current_index,
        "episode_stem": player.get_current_ep_name() or "",
        "volume": player.get_volume(),
        "shuffle_mode": player.shuffle_mode,
        "position_ms": pos_ms,
        "panel_hidden": PANEL_HIDDEN,
        "introdb_skip_enabled": bool(INTRODB_SKIP_ENABLED),
        "introdb_skip_intros": bool(INTRODB_SKIP_INTROS),
        "introdb_skip_outros": bool(INTRODB_SKIP_OUTROS),
        "stream_category": player.current_stream_category or "",
        "stream_name": player.current_stream_name or "",
        "stream_title": player.current_stream_title or "",
        "stream_uploader": player.current_stream_uploader or "",
        "stream_url": player.current_stream_url or "",
        "stream_original_url": player.current_stream_original_url or "",
        "stream_source_type": player.current_stream_source_type or STREAM_SOURCE_DIRECT,
        "resume_show_name": player.resume_show_name or "",
        "resume_episode_index": max(0, player.resume_episode_index),
        "resume_episode_path": player.resume_episode_path,
        "gf2_replay": player.gf2_replay.mode if player.gf2_replay else None,
        "resume_position_ms": max(0, player.resume_position_ms),
        "resume_shuffle_mode": player.resume_shuffle_mode if player.resume_shuffle_mode in VALID_SHUFFLE_MODES else SHUFFLE_OFF,
    }
    if player._restoring_interrupted_show and state["media_kind"] == MEDIA_KIND_SHOW:
        state["position_ms"] = player.resume_position_ms
    player._last_saved_position_ms = pos_ms
    try:
        _atomic_write_json(STATE_FILE, state)
    except Exception as e:
        log.warning("Could not save state: %s", e)


def apply_tv_settings(legacy_volume: int) -> None:
    global settings
    raw = _read_json_file(SETTINGS_FILE, None)
    settings = tv_settings.Settings.load(raw, legacy_volume)
    tv._session_volumes.update(local=settings.local_volume, stream=settings.stream_volume)
    tv._apply_target_volume()
    if raw is None:
        _atomic_write_json(SETTINGS_FILE, asdict(settings))


def update_tv_settings(**changes) -> None:
    global settings
    candidate = settings.updated(**changes)
    _atomic_write_json(SETTINGS_FILE, asdict(candidate))
    with tv._vlc_lock:
        settings = candidate
        if "english_audio" in changes:
            tv._cancel_audio_selection()
    if "english_audio" in changes:
        tv._schedule_audio_selection()
    if "subtitles" in changes:
        tv.schedule_subtitles()


settings = tv_settings.Settings()


def load_state() -> dict:
    raw = _read_json_file(STATE_FILE, {})
    if not isinstance(raw, dict):
        return {}

    state: dict = {}

    last_local_episode = raw.get("last_local_episode")
    if (isinstance(last_local_episode, list) and len(last_local_episode) == 2
            and all(isinstance(value, str) and value for value in last_local_episode)):
        state["last_local_episode"] = tuple(last_local_episode)

    show = raw.get("gf3_show")
    if isinstance(show, dict) and gf3_show.identity(show.get("gf3_token"), show.get("stream_name")):
        state["gf3_show"] = {"gf3_token": show["gf3_token"], "stream_name": show["stream_name"],
                             "sequence": max(0, show["sequence"]) if type(show.get("sequence")) is int else 0,
                             "stale": show.get("stale") is True}
    context = raw.get("online_episode")
    if isinstance(context, dict) and context.get("show_id") == online_catalog.SHOW_ID and online_catalog.catalog.get(context.get("episode_id", "")):
        state["online_episode"] = dict(context)
    resume = raw.get("resume_online_episode")
    if isinstance(resume, dict) and isinstance(resume.get("context"), dict):
        context = resume["context"]
        if context.get("show_id") == online_catalog.SHOW_ID and online_catalog.catalog.get(context.get("episode_id", "")):
            state["resume_online_episode"] = {"context": dict(context), "position_ms": resume.get("position_ms") if isinstance(resume.get("position_ms"), int) and resume["position_ms"] >= 0 else 0}
    state["online_continuation_paused"] = bool(raw.get("online_continuation_paused", False))

    media_kind = raw.get("media_kind", MEDIA_KIND_SHOW)
    state["media_kind"] = media_kind if media_kind in {MEDIA_KIND_SHOW, MEDIA_KIND_STREAM} else MEDIA_KIND_SHOW

    show = raw.get("show")
    if isinstance(show, str) and show:
        state["show"] = show

    ep = raw.get("episode", 0)
    state["episode"] = ep if isinstance(ep, int) and ep >= 0 else 0

    stem = raw.get("episode_stem", "")
    state["episode_stem"] = stem if isinstance(stem, str) else ""

    vol = raw.get("volume", 70)
    vol = vol if isinstance(vol, int) else 70
    state["volume"] = max(0, min(100, vol))

    smode = raw.get("shuffle_mode", SHUFFLE_OFF)
    state["shuffle_mode"] = smode if smode in VALID_SHUFFLE_MODES else SHUFFLE_OFF

    pos = raw.get("position_ms", 0)
    state["position_ms"] = pos if isinstance(pos, int) and pos >= 0 else 0

    panel_hidden = raw.get("panel_hidden", False)
    state["panel_hidden"] = bool(panel_hidden)

    introdb_skip_enabled = raw.get("introdb_skip_enabled", INTRODB_SKIP_ENABLED)
    state["introdb_skip_enabled"] = bool(introdb_skip_enabled)

    # Newer state files store intro/outro independently. Older state files only
    # had one master toggle, so use that old value as the default for both
    # buttons when the per-segment values do not exist yet.
    introdb_skip_intros = raw.get("introdb_skip_intros", introdb_skip_enabled)
    introdb_skip_outros = raw.get("introdb_skip_outros", introdb_skip_enabled)
    state["introdb_skip_intros"] = bool(introdb_skip_intros)
    state["introdb_skip_outros"] = bool(introdb_skip_outros)

    stream_category = raw.get("stream_category", "")
    state["stream_category"] = stream_category if isinstance(stream_category, str) else ""

    stream_name = raw.get("stream_name", "")
    state["stream_name"] = stream_name if isinstance(stream_name, str) else ""

    stream_title = raw.get("stream_title", "")
    state["stream_title"] = stream_title if isinstance(stream_title, str) else ""

    stream_uploader = raw.get("stream_uploader", "")
    state["stream_uploader"] = stream_uploader if isinstance(stream_uploader, str) else ""

    stream_url = raw.get("stream_url", "")
    state["stream_url"] = stream_url if isinstance(stream_url, str) else ""

    stream_original_url = raw.get("stream_original_url", "")
    state["stream_original_url"] = stream_original_url if isinstance(stream_original_url, str) else ""

    source_type = raw.get("stream_source_type", STREAM_SOURCE_DIRECT)
    state["stream_source_type"] = (
        source_type if source_type in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE, STREAM_SOURCE_SPOTIFY} | gf2_media.SOURCES
        else STREAM_SOURCE_DIRECT
    )

    resume_show_name = raw.get("resume_show_name", "")
    state["resume_show_name"] = resume_show_name if isinstance(resume_show_name, str) else ""

    resume_episode_index = raw.get("resume_episode_index", 0)
    state["resume_episode_index"] = resume_episode_index if isinstance(resume_episode_index, int) and resume_episode_index >= 0 else 0

    resume_path = raw.get("resume_episode_path")
    state["resume_episode_path"] = resume_path if isinstance(resume_path, str) else None
    replay = raw.get("gf2_replay")
    state["gf2_replay"] = replay if replay in gf2_media.REPLAY_MODES else None

    resume_position_ms = raw.get("resume_position_ms", 0)
    state["resume_position_ms"] = resume_position_ms if isinstance(resume_position_ms, int) and resume_position_ms >= 0 else 0

    resume_shuffle_mode = raw.get("resume_shuffle_mode", SHUFFLE_OFF)
    state["resume_shuffle_mode"] = resume_shuffle_mode if resume_shuffle_mode in VALID_SHUFFLE_MODES else SHUFFLE_OFF

    return state


def load_suggestions() -> List[Dict]:
    data = _read_json_file(SUGGESTIONS_FILE, [])
    return data if isinstance(data, list) else []


def save_suggestions(suggestions: List[Dict]) -> None:
    try:
        _atomic_write_json(SUGGESTIONS_FILE, suggestions)
    except Exception as e:
        log.warning("Could not save suggestions: %s", e)


def build_suggestions_embed() -> discord.Embed:
    suggestions = load_suggestions()
    if not suggestions:
        desc = "No suggestions yet — be the first to request a show!"
    else:
        lines = []
        for i, s in enumerate(suggestions, 1):
            date_str = time.strftime("%b %d", time.localtime(s.get("timestamp", 0)))
            lines.append(
                f"**{i}.** {s['show_name']}  ·  by {s['suggested_by']}  ·  {date_str}"
            )
        desc = "\n".join(lines[-20:])

    return discord.Embed(
        title="💡  Show Suggestions",
        description=desc,
        color=0xF0A500,
    ).set_footer(
        text="React ✅ / ❌ on suggestion posts in chat to vote  ·  Click below to add yours"
    )


def load_history() -> List[Dict]:
    data = _read_json_file(HISTORY_FILE, [])
    return data if isinstance(data, list) else []


def _save_history(history: List[Dict]) -> None:
    try:
        _atomic_write_json(HISTORY_FILE, history[-HISTORY_MAX_DISK:])
    except Exception as e:
        log.warning("Could not save history: %s", e)


def log_history(
    show: str,
    ep_name: str,
    ep_index: int,
    trigger: str,
    user: str = "Auto",
    stream_url: str = "",
    stream_original_url: str = "",
    stream_source_type: str = "",
    stream_category: str = "",
    stream_title: str = "",
    stream_uploader: str = "",
    online_episode: Optional[Dict[str, str]] = None,
) -> None:
    if not show or not ep_name:
        return

    entry: Dict[str, Any] = {
        "show": show,
        "episode": ep_name,
        "index": ep_index,
        "trigger": trigger,
        "user": user,
        "timestamp": time.time(),
    }

    if online_episode:
        entry["online_episode"] = dict(online_episode)
    if stream_url:
        entry["stream_url"] = stream_url
    if stream_original_url:
        entry["stream_original_url"] = stream_original_url
    if stream_source_type:
        entry["stream_source_type"] = stream_source_type
    if stream_category:
        entry["stream_category"] = stream_category
    if stream_title:
        entry["stream_title"] = stream_title
    if stream_uploader:
        entry["stream_uploader"] = stream_uploader

    with _json_lock_for(HISTORY_FILE):
        history = load_history()
        history.append(entry)
        _save_history(history)
    log.debug("[History] %s — %s (%s by %s)", show, ep_name, trigger, user)


def build_history_embed() -> discord.Embed:
    history = load_history()
    if not history:
        desc = "Nothing watched yet — pick a show to get started!"
    else:
        lines = []
        for entry in reversed(history[-HISTORY_DISPLAY:]):
            label = TRIGGER_LABELS.get(entry.get("trigger", ""), entry.get("trigger", ""))
            user = entry.get("user", "Auto")
            ts = entry.get("timestamp", 0)
            time_str = time.strftime("%b %d %I:%M %p", time.localtime(ts))
            ep_display = str(entry.get("stream_title") or entry["episode"])
            ep_short = ep_display[:45]
            lines.append(
                f"**{entry['show']}**  ·  {ep_short}\n"
                f"↳ *{label}* by **{user}**  ·  {time_str}"
            )
        desc = "\n\n".join(lines)

    return discord.Embed(
        title="📜  Watch History",
        description=desc,
        color=0x2B2D31,
    ).set_footer(
        text=f"Showing last {HISTORY_DISPLAY} entries (most recent first)"
    )


play_queue: List[Dict] = []


GF3_ENABLED = os.getenv("GOONFLIX_GF3_ENABLED", "").strip() == "1"


STREMIO_FILE = "stremio_playlists.json"


def stremio_rows():
    rows = _read_json_file(STREMIO_FILE, {})
    if not isinstance(rows, dict):
        return {}
    return {key: row for key, row in rows.items()
            if isinstance(row, dict) and isinstance(row.get("title"), str)
            and row["title"] and gf3_show.identity(row.get("gf3_token"), row["title"])
            and type(row.get("sequence")) is int and row["sequence"] >= 0}


def remember_show(token, title, *, sequence=0, submitted=None, recover=False):
    identity = gf3_show.identity(token, title)
    if not identity or not isinstance(title, str) or not title.strip():
        return
    name = identity[1].replace("：", ":")
    suffix = re.search(r"\s*·\s*S(\d+)E(\d+)$", name, re.I)
    first = not suffix or tuple(map(int, suffix.groups())) == (1, 1)
    if suffix:
        name = name[:suffix.start()].strip()
    if not name or name == "Goonflix show":
        return
    key = " ".join(unicodedata.normalize("NFKC", name).casefold().split())
    with _json_lock_for(STREMIO_FILE):
        rows = stremio_rows()
        old = rows.get(key)
        if old and old["gf3_token"] == token:
            if sequence <= old["sequence"]:
                return
            old["sequence"] = sequence
        elif old and (not first or old["first"] and (recover or not old.get("expired"))):
            return
        else:
            rows[key] = dict(title=name, gf3_token=token, first=first, sequence=sequence,
                             submitted_at=submitted if recover else time.time())
        _atomic_write_json(STREMIO_FILE, rows)


def recover_stremio():
    for filename in (STATE_FILE, QUEUE_FILE, HISTORY_FILE):
        for path in (filename, filename + ".bak"):
            records = _read_json_file(path, [])
            for item in records if isinstance(records, list) else [records]:
                if not isinstance(item, dict):
                    continue
                record = item.get("gf3_show") or item
                if not isinstance(record, dict) or not record.get("gf3_token"):
                    continue
                seq = record.get("sequence", 0)
                remember_show(record["gf3_token"], record.get("stream_name"),
                              sequence=seq if type(seq) is int and seq >= 0 else 0,
                              submitted=record.get("added_at"), recover=True)


def stremio_progress(token, sequence, *, expired=None):
    with _json_lock_for(STREMIO_FILE):
        rows = stremio_rows()
        for row in rows.values():
            if row["gf3_token"] == token:
                if sequence > row["sequence"] or expired is not None:
                    row["sequence"] = max(sequence, row["sequence"])
                    if expired is not None:
                        row["expired"] = expired
                    _atomic_write_json(STREMIO_FILE, rows)
                return row["sequence"]
    return sequence


def load_queue() -> None:
    global play_queue
    try:
        data = _read_json_file(QUEUE_FILE, [])
        play_queue = data if isinstance(data, list) else []
        changed = False
        for item in play_queue:
            if not isinstance(item, dict):
                continue
            if item.get("media_kind") == MEDIA_KIND_STREAM:
                if not item.get("queue_id"):
                    item["queue_id"] = f"stream-{time.time_ns()}-{random.randint(1000, 9999)}"
                    changed = True
                if not item.get("stream_original_url") and item.get("stream_url"):
                    item["stream_original_url"] = item.get("stream_url")
                    changed = True
                source_type = str(item.get("stream_source_type") or "").strip().lower()
                if source_type == STREAM_SOURCE_YOUTUBE and not item.get("prefetch_status"):
                    item["prefetch_status"] = "pending"
                    changed = True
                if source_type == STREAM_SOURCE_SPOTIFY:
                    spotify_status = str(item.get("spotify_prefetch_status") or item.get("prefetch_status") or "").strip().lower()
                    if spotify_status == "resolving":
                        item["spotify_prefetch_status"] = "pending"
                        item["prefetch_status"] = "pending"
                        changed = True
                    elif not spotify_status:
                        item["spotify_prefetch_status"] = "pending"
                        item["prefetch_status"] = "pending"
                        changed = True
        if changed:
            save_queue()
        if play_queue:
            log.info("TV queue restored — %d item(s)", len(play_queue))
    except Exception:
        play_queue = []


def save_queue() -> None:
    try:
        _atomic_write_json(QUEUE_FILE, play_queue)
    except Exception as e:
        log.warning("Could not save TV queue: %s", e)


def add_to_queue(show_name: str, episode_index: int, episode_name: str, added_by: str) -> None:
    play_queue.append(
        {
            "media_kind": MEDIA_KIND_SHOW,
            "show_name": show_name,
            "episode_index": episode_index,
            "episode_name": episode_name,
            "added_by": added_by,
            "added_at": time.time(),
        }
    )
    save_queue()
    log.info(
        "TV queued: %s ep %d (by %s) — queue size: %d",
        show_name,
        episode_index + 1,
        added_by,
        len(play_queue),
    )


def add_stream_to_queue(
    stream_name: str,
    stream_url: str,
    added_by: str,
    stream_category: str = USER_STREAMS_CATEGORY,
    stream_source_type: str = "",
    *,
    extra_fields: Optional[Dict[str, Any]] = None,
    auto_prefetch: bool = True,
    insert_at: Optional[int] = None,
) -> Dict[str, Any]:
    normalized_source_type = str(stream_source_type or "").strip().lower()
    if normalized_source_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE, STREAM_SOURCE_SPOTIFY} | gf2_media.SOURCES:
        if spotify_tools.is_spotify_url(stream_url):
            normalized_source_type = STREAM_SOURCE_SPOTIFY
        elif yt_tools.is_youtube_url(stream_url):
            normalized_source_type = STREAM_SOURCE_YOUTUBE
        else:
            normalized_source_type = STREAM_SOURCE_DIRECT

    item: Dict[str, Any] = {
        "queue_id": f"stream-{time.time_ns()}",
        "media_kind": MEDIA_KIND_STREAM,
        "stream_name": str(stream_name or "Queued Stream").strip() or "Queued Stream",
        "stream_url": stream_url,
        "stream_original_url": stream_url,
        "stream_category": str(stream_category or USER_STREAMS_CATEGORY).strip() or USER_STREAMS_CATEGORY,
        "stream_source_type": normalized_source_type,
        "added_by": added_by,
        "added_at": time.time(),
        "prefetch_status": "pending" if normalized_source_type in {STREAM_SOURCE_YOUTUBE, STREAM_SOURCE_SPOTIFY} else "ready",
    }

    if isinstance(extra_fields, dict):
        item.update(extra_fields)

    if normalized_source_type == STREAM_SOURCE_SPOTIFY:
        item["spotify_prefetch_status"] = "pending"

    if insert_at is None:
        play_queue.append(item)
    else:
        safe_insert_at = max(0, min(int(insert_at), len(play_queue)))
        play_queue.insert(safe_insert_at, item)
    save_queue()
    log.info(
        "Stream queued: %s (%s) by %s — queue size: %d",
        stream_name,
        normalized_source_type,
        added_by,
        len(play_queue),
    )
    if auto_prefetch:
        schedule_queue_stream_prefetch(item)
    return item


def build_queue_embed() -> discord.Embed:
    if not play_queue:
        desc = "The queue is empty.\nBrowse the library to add shows or submit streams!"
    else:
        lines = []
        for i, item in enumerate(play_queue, 1):
            kind = item.get("media_kind", MEDIA_KIND_SHOW)
            added_by = item.get("added_by", "Unknown")
            if kind == MEDIA_KIND_STREAM:
                stream_name = str(item.get("stream_name") or "Queued Stream")
                source_type = str(item.get("stream_source_type") or "").lower()
                source_label = "Spotify" if source_type == STREAM_SOURCE_SPOTIFY else ("YouTube" if source_type == STREAM_SOURCE_YOUTUBE else "Direct Stream")
                stream_category = str(item.get("stream_category") or USER_STREAMS_CATEGORY)
                prefetch_status = str(item.get("prefetch_status") or "").strip().lower()
                spotify_status = str(item.get("spotify_prefetch_status") or prefetch_status).strip().lower()
                status_badge = ""
                if source_type == STREAM_SOURCE_YOUTUBE:
                    if prefetch_status == "ready":
                        status_badge = "  ·  ready"
                    elif prefetch_status == "resolving":
                        status_badge = "  ·  resolving now"
                    elif prefetch_status == "pending":
                        status_badge = "  ·  resolves on play"
                    elif prefetch_status == "error":
                        status_badge = "  ·  will retry on play"

                    playlist_total = _playlist_item_total(item)
                    playlist_index = _playlist_item_index(item)
                    if playlist_total > 0 and playlist_index > 0:
                        status_badge += f"  ·  playlist {playlist_index}/{playlist_total}"
                elif source_type == STREAM_SOURCE_SPOTIFY:
                    if spotify_status == "ready":
                        status_badge = "  ·  lyrics ready"
                    elif spotify_status == "no_lyrics":
                        status_badge = "  ·  no synced lyrics"
                    elif spotify_status in {"pending", "resolving"}:
                        status_badge = "  ·  lyrics resolving"
                    elif spotify_status == "error":
                        status_badge = "  ·  lyrics retry"

                    collection_total = _spotify_collection_item_total(item)
                    collection_index = _spotify_collection_item_index(item)
                    if collection_total > 0 and collection_index > 0:
                        collection_type = str(item.get("spotify_collection_type") or "playlist").strip().lower()
                        collection_label = "album" if collection_type == "album" else "playlist"
                        status_badge += f"  ·  {collection_label} {collection_index}/{collection_total}"
                lines.append(
                    f"**{i}.** {stream_name[:45]}  ·  {source_label}{status_badge}\n"
                    f"↳ {stream_category}  ·  added by {added_by}"
                )
            else:
                lines.append(
                    f"**{i}.** {item['show_name']}  ·  Ep {item['episode_index'] + 1}: "
                    f"{item['episode_name'][:35]}\n"
                    f"↳ added by {added_by}"
                )
        desc = "\n\n".join(lines[:10])
        if len(play_queue) > 10:
            desc += f"\n\n*… and {len(play_queue) - 10} more*"

    return discord.Embed(
        title=f"📑  Watch Queue  ·  {len(play_queue)} item(s)",
        description=desc,
        color=0x5865F2,
    ).set_footer(text="Queue auto-loads when the current show or stream ends")


def _episode_relative_sort_key(episode_path: Path, show_folders: List[Path]) -> List[object]:
    """Sort merged episodes by their in-show path, not by library root path.

    When the same show is split across a local folder and a mounted/network
    folder, absolute paths would sort in root blocks. Using the path relative to
    the matching show folder keeps episodes integrated alphabetically/naturally.
    """
    for show_folder in show_folders:
        try:
            relative = episode_path.relative_to(show_folder)
            return _natural_key(str(relative))
        except ValueError:
            continue
        except Exception:
            break

    return _natural_key(episode_path.name)


def _sort_show_library_maps(
    shows: Dict[str, List[Path]],
    folders_by_show: Dict[str, List[Path]],
    libraries_by_show: Dict[str, List[str]],
) -> Tuple[Dict[str, List[Path]], Dict[str, List[Path]], Dict[str, List[str]]]:
    """Return show maps in one natural alphabetical order across all roots."""
    ordered_names = sorted(shows.keys(), key=_natural_key)

    sorted_shows: Dict[str, List[Path]] = {}
    sorted_folders: Dict[str, List[Path]] = {}
    sorted_libraries: Dict[str, List[str]] = {}

    for show_name in ordered_names:
        folders = list(folders_by_show.get(show_name, []))
        episodes = list(shows.get(show_name, []))
        episodes.sort(key=lambda ep: _episode_relative_sort_key(ep, folders))

        sorted_shows[show_name] = episodes
        sorted_folders[show_name] = folders
        sorted_libraries[show_name] = list(libraries_by_show.get(show_name, []))

    return sorted_shows, sorted_folders, sorted_libraries


def _clean_folder_name_for_matching(name: str) -> str:
    text = str(name or "").strip().lower()
    text = re.sub(r"[_\-.]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _clean_show_display_name(raw_name: str) -> str:
    """Return a friendly show title from messy release/NAS folder names.

    The display cleanup is intentionally conservative with standalone year
    remakes such as "Avatar the Last Airbender (2024)". It removes the release
    clutter that normally follows a title — season folders, COMPLETE tags,
    bitrate/quality tags, codec tags, and release groups — while keeping the
    actual series title readable in Discord.
    """
    original = str(raw_name or "").strip()
    if not original:
        return "Unknown Show"

    text = original.replace("_", " ").replace(".", " ")
    text = re.sub(r"\s+", " ", text).strip()

    release_hint = bool(re.search(
        r"\b(season|s\s*\d{1,3}\b|complete|web[- ]?rip|webrip|web[- ]?dl|bluray|brrip|dvdrip|hdtv|nf|x26[45]|h\s*26[45]|hevc|aac|galaxytv|tgx|maxillion)\b",
        text,
        flags=re.I,
    ))

    # Remove bracketed release groups/quality notes, but keep a plain year when
    # it is likely part of the actual title/remake name.
    def _strip_bracket(match: re.Match[str]) -> str:
        inner = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if re.fullmatch(r"(?:19|20)\d{2}", inner) and not release_hint:
            return match.group(0)
        if re.fullmatch(r"(?:19|20)\d{2}", inner) and release_hint:
            return " "
        if re.search(r"\b(\d{3,4}p|complete|web[- ]?rip|webrip|web[- ]?dl|bluray|brrip|dvdrip|hdtv|x26[45]|h\s*26[45]|hevc|aac|nf|tgx|galaxytv|maxillion)\b", inner, flags=re.I):
            return " "
        # Torrent release groups are usually square/braced tags. Remove those;
        # keep parentheses unless they clearly looked like release clutter above.
        if match.group(2) is not None or match.group(3) is not None:
            return " "
        return match.group(0)

    text = re.sub(r"\(([^)]*)\)|\[([^\]]*)\]|\{([^}]*)\}", _strip_bracket, text)
    text = re.sub(r"\s+", " ", text).strip(" -–—_")

    # Title followed by Season/S01/S02/etc. These are usually release folders
    # that should merge into the base show.
    text = re.sub(r"\s*[-–—]?\s*Season\s+\d{1,3}\b.*$", "", text, flags=re.I).strip()
    text = re.sub(r"\s*[-–—]?\s*S\s*\d{1,3}\b.*$", "", text, flags=re.I).strip()

    # Drop common trailing quality/codec/source/release tags.
    cleanup_patterns = [
        r"\b(?:2160p|1440p|1080p|720p|480p|360p)\b.*$",
        # Some NAS folders use bare quality numbers, e.g.
        # "It's Always Sunny in Philadelphia 480" instead of "480p".
        r"\b(?:2160|1440|1080|720|480|360)\b.*$",
        r"\b(?:complete|web[- ]?rip|webrip|web[- ]?dl|bluray|brrip|dvdrip|hdtv|hdrip)\b.*$",
        r"\b(?:x26[45]|h\s*26[45]|hevc|aac|nf|amzn|proper|repack)\b.*$",
    ]
    for pattern in cleanup_patterns:
        text = re.sub(r"\s*[-–—]?\s*" + pattern, "", text, flags=re.I).strip()

    text = re.sub(r"\s+", " ", text).strip(" -–—_")
    return text or original or "Unknown Show"


SHOW_CANONICAL_ALIASES: Dict[str, str] = {
    # Known title aliases that are real duplicates in messy TV/NAS libraries.
    # Keep this exact and conservative so remakes/spinoffs stay separate unless
    # they are explicitly listed here.
    "spongebob": "spongebob squarepants",
    "sponge bob": "spongebob squarepants",
    "teen titans 2002": "teen titans",
    "love death robots": "love death and robots",
}

SHOW_PREFERRED_DISPLAY_NAMES: Dict[str, str] = {
    "its always sunny in philadelphia": "It's Always Sunny in Philadelphia",
    "love death and robots": "Love Death And Robots",
    "spongebob squarepants": "SpongeBob SquarePants",
    "teen titans": "Teen Titans",
}


def _raw_show_canonical_key(show_name: str) -> str:
    display = _clean_show_display_name(show_name).lower()
    display = display.replace("&", " and ")
    display = display.replace("+", " and ")
    display = re.sub(r"[’']", "", display)
    display = re.sub(r"[^a-z0-9]+", " ", display)
    display = re.sub(r"\s+", " ", display).strip()
    return display


def _show_canonical_key(show_name: str) -> str:
    """Canonical key used only for merging messy duplicate show folders."""
    key = _raw_show_canonical_key(show_name)
    return SHOW_CANONICAL_ALIASES.get(key, key)


def _preferred_show_display_name(cleaned_show_name: str, canonical_key: str) -> str:
    """Return the display name to use after alias merging."""
    preferred = SHOW_PREFERRED_DISPLAY_NAMES.get(canonical_key)
    if preferred:
        return preferred
    return cleaned_show_name


def _is_ignored_filesystem_entry(path: Path) -> bool:
    name = str(getattr(path, "name", "") or "")
    lowered = name.lower()
    if not name:
        return True
    if name in {".", ".."}:
        return True
    if any(name.startswith(prefix) for prefix in IGNORED_FILE_PREFIXES):
        return True
    if lowered in {".ds_store", "thumbs.db", "desktop.ini"}:
        return True
    return False


def _is_ignored_directory(path: Path) -> bool:
    if _is_ignored_filesystem_entry(path):
        return True
    return str(path.name or "").strip().lower() in IGNORED_DIRECTORY_NAMES


def _is_generic_container_folder(path: Path) -> bool:
    """Return True for folder names that usually wrap real show folders.

    A NAS export often has an extra "New folder"/"Shows"/"TV" level. Treating
    that wrapper as the show name makes the bot scan a huge subtree and creates
    fake shows such as "New folder". These folders are flattened only when they
    do not contain video files directly.
    """
    cleaned = _clean_folder_name_for_matching(path.name)
    if cleaned in GENERIC_CONTAINER_FOLDER_NAMES:
        return True
    return bool(re.fullmatch(r"new folder(?: \d+| \(\d+\))?", cleaned))


def _folder_has_direct_video_files(folder: Path) -> bool:
    try:
        for item in folder.iterdir():
            try:
                if item.is_file() and item.suffix.lower() in VIDEO_EXTENSIONS:
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def _iter_show_candidate_folders(base: Path) -> List[Path]:
    """Return top-level folders that should be treated as shows.

    This keeps normal show folders like "Breaking Bad/Season 01/..." intact, but
    flattens obvious wrapper folders like "New folder" so the real children are
    scanned as individual shows.
    """
    candidates: List[Path] = []
    stack: List[Path] = []

    try:
        children = sorted(base.iterdir(), key=lambda p: _natural_key(p.name))
    except OSError:
        raise

    for child in children:
        try:
            if child.is_dir() and not _is_ignored_directory(child):
                stack.append(child)
        except OSError:
            log.warning("Skipping inaccessible folder while scanning library '%s': %s", base, child)

    while stack:
        folder = stack.pop(0)
        if _is_generic_container_folder(folder) and not _folder_has_direct_video_files(folder):
            try:
                nested = sorted(folder.iterdir(), key=lambda p: _natural_key(p.name))
            except OSError as e:
                log.warning("Skipping inaccessible container folder '%s': %s", folder, e)
                continue

            expanded = 0
            for child in nested:
                try:
                    if child.is_dir() and not _is_ignored_directory(child):
                        stack.append(child)
                        expanded += 1
                except OSError:
                    log.warning("Skipping inaccessible folder while expanding '%s': %s", folder, child)
            if expanded:
                log.info("Flattening generic library container '%s' into %d show folder(s)", folder.name, expanded)
            continue

        candidates.append(folder)

    return sorted(candidates, key=lambda p: _natural_key(str(p.relative_to(base))) if _is_relative_to(p, base) else _natural_key(p.name))


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except Exception:
        return False


def _episode_dedupe_key(episode_path: Path, show_folder: Path) -> str:
    """Return a stable key used to avoid duplicate episodes across libraries.

    Exact matching is not enough when two libraries store the same episode with
    slightly different names. Prefer a strict SxxEyy/SxxEyyEzz marker when one is
    present; otherwise fall back to the normalized in-show relative path.
    """
    try:
        relative_text = str(episode_path.relative_to(show_folder))
    except Exception:
        relative_text = episode_path.name

    value = relative_text.lower()
    multi_match = re.search(r"\bs\s*0*(\d{1,3})\s*e\s*0*(\d{1,4})(?:\s*e\s*0*(\d{1,4}))?\b", value, flags=re.I)
    if multi_match:
        season = int(multi_match.group(1))
        episode = int(multi_match.group(2))
        extra = multi_match.group(3)
        if extra:
            return f"s{season:03d}e{episode:04d}e{int(extra):04d}"
        return f"s{season:03d}e{episode:04d}"

    value = re.sub(r"[\\/]+", "/", value)
    value = re.sub(r"[_\-.]+", " ", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def collect_episodes(show_folder: Path) -> List[Path]:
    """Collect playable episode files from one show folder.

    The scanner intentionally ignores subtitles, artwork, AppleDouble files,
    uTorrent leftovers, and other NAS clutter. It also avoids pathlib.rglob()
    because rglob/stat chains can block badly on SMB shares when a directory is
    slow or inaccessible.
    """
    result: List[Path] = []
    warned_exts: set[str] = set()

    def _check(f: Path) -> None:
        if _is_ignored_filesystem_entry(f):
            return
        ext = f.suffix.lower()
        if not ext or ext in IGNORED_EXTENSIONS:
            return
        if ext not in VIDEO_EXTENSIONS and ext not in warned_exts:
            warned_exts.add(ext)
            log.debug(
                "Skipping unexpected file type '%s' in '%s' (e.g. '%s')",
                ext,
                show_folder.name,
                f.name,
            )

    root_videos: List[Path] = []
    sub_videos: List[Path] = []

    try:
        top_items = list(show_folder.iterdir())
    except OSError as e:
        log.warning("Could not open show folder '%s': %s", show_folder, e)
        return []

    for item in top_items:
        try:
            if _is_ignored_filesystem_entry(item):
                continue
            if item.is_file():
                if item.suffix.lower() in VIDEO_EXTENSIONS:
                    root_videos.append(item)
                else:
                    _check(item)
        except OSError as e:
            log.debug("Skipping inaccessible file '%s': %s", item, e)

    for root, dirnames, filenames in os.walk(show_folder, topdown=True, followlinks=False):
        root_path = Path(root)
        if root_path == show_folder:
            # Root files were handled above so they stay ahead of season folders.
            pass

        kept_dirs: List[str] = []
        for dirname in sorted(dirnames, key=_natural_key):
            dpath = root_path / dirname
            if _is_ignored_directory(dpath):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        if root_path == show_folder:
            continue

        for filename in sorted(filenames, key=_natural_key):
            item = root_path / filename
            if _is_ignored_filesystem_entry(item):
                continue
            ext = item.suffix.lower()
            if ext in VIDEO_EXTENSIONS:
                sub_videos.append(item)
            else:
                _check(item)

    root_videos.sort(key=lambda p: _natural_key(p.name))
    sub_videos.sort(key=lambda p: _natural_key(str(p.relative_to(show_folder))) if _is_relative_to(p, show_folder) else _natural_key(p.name))
    result.extend(root_videos)
    result.extend(sub_videos)
    return result


shows_cache: Dict[str, List[Path]] = {}
show_folders_cache: Dict[str, List[Path]] = {}
show_library_cache: Dict[str, List[str]] = {}
active_library_roots_cache: List[Dict[str, Any]] = []
missing_library_roots_cache: List[Dict[str, Any]] = []
_library_availability_signature: Tuple[Tuple[str, str, str, str], ...] = ()
_library_last_auto_refresh_at = 0.0
streams_cache: Dict[str, List[Dict[str, Any]]] = {}


def is_spotify_url(url: str) -> bool:
    return spotify_tools.is_spotify_url(url)


def is_youtube_url(url: str) -> bool:
    return yt_tools.is_youtube_url(url)


def is_youtube_playlist_url(url: str) -> bool:
    checker = getattr(yt_tools, "is_youtube_playlist_url", None)
    if callable(checker):
        return bool(checker(url))
    return False


def get_youtube_playlist_items(
    url: str,
    *,
    max_items: int = YOUTUBE_PLAYLIST_INITIAL_WINDOW,
    start_index: int = 1,
) -> List[Dict[str, str]]:
    getter = getattr(yt_tools, "get_youtube_playlist_items", None)
    if callable(getter):
        return getter(url, max_items=max_items, start_index=start_index)
    return []


def normalize_youtube_playlist_url(url: str) -> str:
    normalizer = getattr(yt_tools, "normalize_youtube_playlist_url", None)
    if callable(normalizer):
        normalized = str(normalizer(url) or "").strip()
        if normalized:
            return normalized
    return _normalize_youtube_playlist_url(url)


def _extract_youtube_playlist_id(playlist_url: str) -> str:
    """Return the YouTube playlist/list ID from a URL, or an empty string."""
    value = str(playlist_url or "").strip()
    if not value:
        return ""

    try:
        parsed = urlparse(value)
        query = parse_qs(parsed.query or "")
        for raw in query.get("list", []):
            playlist_id = str(raw or "").strip()
            if playlist_id:
                return playlist_id
    except Exception:
        return ""

    # Allows a bare playlist ID to be used internally/tests without treating a
    # random full URL as an ID. YouTube playlist IDs commonly start with PL/OL/RD.
    if "://" not in value and "/" not in value and re.fullmatch(r"[A-Za-z0-9_-]{10,}", value):
        return value

    return ""


def _normalize_youtube_playlist_url(playlist_url: str) -> str:
    normalizer = getattr(yt_tools, "normalize_youtube_playlist_url", None)
    if callable(normalizer):
        normalized = str(normalizer(playlist_url) or "").strip()
        if normalized:
            return normalized

    playlist_id = _extract_youtube_playlist_id(playlist_url)
    if playlist_id:
        return f"https://www.youtube.com/playlist?list={playlist_id}"
    return str(playlist_url or "").strip()


def _same_youtube_playlist_url(left: str, right: str) -> bool:
    left_id = _extract_youtube_playlist_id(left)
    right_id = _extract_youtube_playlist_id(right)
    if left_id and right_id:
        return left_id == right_id
    return _normalize_youtube_playlist_url(left) == _normalize_youtube_playlist_url(right)


def _streams_file_path() -> Path:
    stream_file = Path(STREAMS_FILE)
    if stream_file.exists():
        return stream_file

    module_file = Path(__file__).with_name(STREAMS_FILE)
    if module_file.exists():
        return module_file

    return stream_file


def _playlist_exists_in_items(items: Any, playlist_url: str) -> bool:
    if not isinstance(items, list):
        return False

    for item in items:
        if not isinstance(item, dict):
            continue
        saved_url = str(item.get("url") or "").strip()
        if saved_url and _same_youtube_playlist_url(saved_url, playlist_url):
            return True

    return False


def is_youtube_playlist_in_streams(playlist_url: str) -> bool:
    """Return True if this YouTube playlist is already saved in Streams.json/cache."""
    playlist_url = str(playlist_url or "").strip()
    if not playlist_url:
        return False

    if _playlist_exists_in_items(streams_cache.get(YOUTUBE_PLAYLISTS_CATEGORY, []), playlist_url):
        return True

    stream_file = _streams_file_path()
    if not stream_file.exists():
        return False

    try:
        with open(stream_file, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return False

    if not isinstance(raw, dict):
        return False

    return _playlist_exists_in_items(raw.get(YOUTUBE_PLAYLISTS_CATEGORY, []), playlist_url)


def add_youtube_playlist_to_streams(name: str, url: str, added_by: str) -> bool:
    """Save a YouTube playlist into Streams.json under YT-Playlists.

    Returns True when a new item was saved, or False when the playlist already
    exists. Duplicates are detected using the YouTube list/playlist ID.
    """
    playlist_url = _normalize_youtube_playlist_url(url)
    if not playlist_url:
        return False

    stream_file = _streams_file_path()
    raw: Dict[str, Any] = {}

    if stream_file.exists():
        try:
            with open(stream_file, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                raw = loaded
        except Exception as e:
            log.warning("Could not read streams file before saving playlist '%s': %s", stream_file, e)

    items = raw.get(YOUTUBE_PLAYLISTS_CATEGORY)
    if not isinstance(items, list):
        items = []
        raw[YOUTUBE_PLAYLISTS_CATEGORY] = items

    if _playlist_exists_in_items(items, playlist_url):
        load_streams_cache()
        return False

    playlist_name = str(name or "").strip() or "Untitled Playlist"

    items.append(
        {
            "name": playlist_name[:100],
            "url": playlist_url,
            "source_type": STREAM_SOURCE_YOUTUBE,
            "added_by": str(added_by or "Unknown").strip() or "Unknown",
            "added_at": time.time(),
        }
    )

    try:
        _atomic_write_json(stream_file, raw)
    except Exception as e:
        log.warning("Could not save YouTube playlist to streams file '%s': %s", stream_file, e)
        raise

    load_streams_cache()
    return True


def is_spotify_playlist_url(url: str) -> bool:
    checker = getattr(spotify_tools, "is_spotify_playlist_url", None)
    if callable(checker):
        return bool(checker(url))
    return False


def is_spotify_album_url(url: str) -> bool:
    checker = getattr(spotify_tools, "is_spotify_album_url", None)
    if callable(checker):
        return bool(checker(url))
    return False


def is_spotify_collection_url(url: str) -> bool:
    checker = getattr(spotify_tools, "is_spotify_collection_url", None)
    if callable(checker):
        return bool(checker(url))
    return is_spotify_playlist_url(url) or is_spotify_album_url(url)


def get_spotify_collection_items(
    url: str,
    *,
    max_items: int = SPOTIFY_COLLECTION_INITIAL_WINDOW,
    start_index: int = 1,
) -> List[Dict[str, Any]]:
    if not is_spotify_collection_url(url):
        return []

    safe_start = max(1, int(start_index or 1))
    safe_limit = max(1, int(max_items or SPOTIFY_COLLECTION_INITIAL_WINDOW))
    offset = safe_start - 1

    metadata: Dict[str, Any] = {}
    meta_getter = getattr(spotify_tools, "get_collection_metadata", None)
    if callable(meta_getter):
        try:
            raw_meta = meta_getter(url)
            if isinstance(raw_meta, dict):
                metadata = dict(raw_meta)
        except Exception as e:
            log.warning("[Spotify Collection] Metadata lookup failed: %s", e)

    getter = getattr(spotify_tools, "fetch_collection_tracks", None)
    if not callable(getter):
        return []

    tracks = getter(url, limit=safe_limit, offset=offset)
    if not isinstance(tracks, list):
        return []

    collection_type = str(metadata.get("type") or ("album" if is_spotify_album_url(url) else "playlist")).strip().lower()
    collection_name = str(metadata.get("name") or ("Spotify Album" if collection_type == "album" else "Spotify Playlist")).strip()
    collection_owner = str(metadata.get("owner") or "").strip()
    try:
        collection_total = int(metadata.get("total_tracks") or 0)
    except Exception:
        collection_total = 0
    if collection_total <= 0:
        collection_total = offset + len(tracks)

    result: List[Dict[str, Any]] = []
    for idx, track in enumerate(tracks, start=safe_start):
        if not isinstance(track, dict):
            continue
        track_url = str(track.get("open_url") or track.get("url") or "").strip()
        if not track_url:
            continue
        title = str(track.get("display_title") or track.get("title") or "Spotify Track").strip() or "Spotify Track"
        artists = str(track.get("artists") or collection_owner or "Spotify").strip() or "Spotify"
        entry = dict(track)
        entry.update({
            "url": track_url,
            "title": title,
            "artists": artists,
            "index": idx,
            "spotify_collection_url": str(url or "").strip(),
            "spotify_collection_name": collection_name,
            "spotify_collection_type": collection_type,
            "spotify_collection_total": collection_total,
            "spotify_collection_owner": collection_owner,
        })
        result.append(entry)

    return result


def _playlist_entry_stream_name(entry: Dict[str, str], fallback: str = "YouTube Stream") -> str:
    title = str(entry.get("title") or "").strip()
    if title:
        return title[:100]
    index = str(entry.get("index") or "").strip()
    if index:
        return f"Playlist Video {index}"
    return fallback


def _playlist_entry_stream_category(entry: Dict[str, str], fallback: str = USER_STREAMS_CATEGORY) -> str:
    return (
        str(entry.get("uploader") or "").strip()
        or str(entry.get("playlist_title") or "").strip()
        or str(fallback or USER_STREAMS_CATEGORY).strip()
        or USER_STREAMS_CATEGORY
    )[:100]


def _playlist_entry_index(entry: Dict[str, str], fallback: int = 1) -> int:
    try:
        return max(1, int(str(entry.get("index") or fallback).strip()))
    except Exception:
        return max(1, int(fallback or 1))


def _playlist_entry_total(entry: Dict[str, str], fallback: int = 0) -> int:
    for key in ("playlist_total", "youtube_playlist_total", "total", "playlist_count", "n_entries"):
        try:
            value = int(str(entry.get(key) or "").strip())
        except Exception:
            continue
        if value > 0:
            return value

    try:
        return max(0, int(fallback or 0))
    except Exception:
        return 0


def _playlist_item_total(item: Dict[str, Any]) -> int:
    for key in ("youtube_playlist_total", "playlist_total", "total", "playlist_count", "n_entries"):
        try:
            value = int(str(item.get(key) or "").strip())
        except Exception:
            continue
        if value > 0:
            return value
    return 0


def _playlist_item_index(item: Dict[str, Any], fallback: int = 1) -> int:
    try:
        return max(1, int(str(item.get("youtube_playlist_index") or item.get("playlist_index") or fallback).strip()))
    except Exception:
        return max(1, int(fallback or 1))


def _youtube_playlist_entry_metadata(entry: Dict[str, Any]) -> Dict[str, str]:
    """Small JSON-safe metadata payload saved with queued playlist items.

    get_youtube_playlist_items() already has title/uploader/index data. Keeping
    that metadata with the queue means playback can use it as a fallback and,
    when yt_core supports it, pass it into the resolver instead of forcing extra
    metadata lookups just to learn the same title/uploader again.
    """
    if not isinstance(entry, dict):
        return {}

    metadata: Dict[str, str] = {}
    for source_key, target_key in (
        ("title", "title"),
        ("uploader", "uploader"),
        ("channel", "uploader"),
        ("playlist_title", "playlist_title"),
        ("id", "id"),
        ("video_id", "id"),
        ("url", "webpage_url"),
        ("webpage_url", "webpage_url"),
        ("thumbnail", "thumbnail"),
        ("duration", "duration"),
        ("duration_string", "duration_string"),
    ):
        value = str(entry.get(source_key) or "").strip()
        if value and target_key not in metadata:
            metadata[target_key] = value[:500]

    return metadata


def _youtube_metadata_from_queue_item(item: Dict[str, Any]) -> Dict[str, str]:
    if not isinstance(item, dict):
        return {}

    metadata = item.get("youtube_playlist_item_metadata")
    if not isinstance(metadata, dict):
        metadata = item.get("youtube_metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    safe: Dict[str, str] = {}
    for key, value in metadata.items():
        value_text = str(value or "").strip()
        if value_text:
            safe[str(key)] = value_text[:500]

    # Queue fields are still useful fallbacks if the stored metadata came from
    # an older queue file that predates youtube_playlist_item_metadata.
    title = str(item.get("stream_name") or "").strip()
    uploader = str(item.get("stream_category") or "").strip()
    if title and "title" not in safe:
        safe["title"] = title[:500]
    if uploader and "uploader" not in safe:
        safe["uploader"] = uploader[:500]

    return safe


def _merge_youtube_metadata(
    resolved_metadata: Optional[Dict[str, Any]],
    stored_metadata: Optional[Dict[str, str]],
) -> Dict[str, str]:
    merged: Dict[str, str] = {}

    if isinstance(stored_metadata, dict):
        for key, value in stored_metadata.items():
            value_text = str(value or "").strip()
            if value_text:
                merged[str(key)] = value_text[:500]

    if isinstance(resolved_metadata, dict):
        for key, value in resolved_metadata.items():
            value_text = str(value or "").strip()
            if value_text:
                key_text = str(key)
                # The selected-format HTTP context is JSON-encoded and may be
                # longer than normal title/uploader metadata. Do not truncate it
                # to the Discord-display metadata limit.
                limit = 8000 if key_text.startswith("_video_http_headers_") or key_text.startswith("_audio_http_headers_") else 500
                merged[key_text] = value_text[:limit]

    return merged


def _playlist_extra_fields(entry: Dict[str, str], playlist_url: str) -> Dict[str, Any]:
    item_index = _playlist_entry_index(entry)
    playlist_title = str(entry.get("playlist_title") or "YouTube Playlist").strip() or "YouTube Playlist"
    playlist_total = _playlist_entry_total(entry)
    playlist_metadata = _youtube_playlist_entry_metadata(entry)
    extra: Dict[str, Any] = {
        "youtube_playlist_url": str(playlist_url or entry.get("playlist_url") or "").strip(),
        "youtube_playlist_index": item_index,
        "youtube_playlist_title": playlist_title,
        "youtube_playlist_buffered_at": time.time(),
        "youtube_playlist_item_metadata": playlist_metadata,
        "youtube_metadata": playlist_metadata,
    }
    if playlist_total > 0:
        extra["youtube_playlist_total"] = playlist_total
    return extra


def get_queue_quantity_label(first_item: Optional[Dict[str, Any]] = None) -> str:
    """Human-friendly queue count.

    For lazy YouTube playlists this reports the full remaining playlist count,
    not just the small number of playlist entries physically buffered.
    """
    if not play_queue:
        return "empty"

    item = first_item if isinstance(first_item, dict) else play_queue[0]
    if not isinstance(item, dict):
        return f"+{len(play_queue) - 1} more" if len(play_queue) > 1 else "only item"

    playlist_url = str(item.get("youtube_playlist_url") or "").strip()
    if playlist_url and _same_youtube_playlist(item, playlist_url):
        playlist_total = _playlist_item_total(item)
        playlist_index = _playlist_item_index(item)
        same_playlist_loaded = sum(
            1
            for queued_item in play_queue
            if isinstance(queued_item, dict) and _same_youtube_playlist(queued_item, playlist_url)
        )
        other_queued = max(0, len(play_queue) - same_playlist_loaded)

        if playlist_total > 0 and playlist_index > 0:
            remaining = max(1, playlist_total - playlist_index + 1)
            if remaining == 1:
                label = "last playlist video"
            else:
                label = f"{remaining} playlist videos remaining"

            if other_queued:
                label += f" · +{other_queued} other queued"
            return label

        if same_playlist_loaded > 1:
            return f"{same_playlist_loaded} playlist videos loaded"
        return "playlist video loaded"

    collection_url = str(item.get("spotify_collection_url") or "").strip()
    if collection_url and _same_spotify_collection(item, collection_url):
        collection_total = _spotify_collection_item_total(item)
        collection_index = _spotify_collection_item_index(item)
        same_collection_loaded = sum(
            1
            for queued_item in play_queue
            if isinstance(queued_item, dict) and _same_spotify_collection(queued_item, collection_url)
        )
        other_queued = max(0, len(play_queue) - same_collection_loaded)
        collection_type = str(item.get("spotify_collection_type") or "playlist").strip().lower()
        noun = "album track" if collection_type == "album" else "playlist track"
        plural_noun = "album tracks" if collection_type == "album" else "playlist tracks"

        if collection_total > 0 and collection_index > 0:
            remaining = max(1, collection_total - collection_index + 1)
            if remaining == 1:
                label = f"last {noun}"
            else:
                label = f"{remaining} {plural_noun} remaining"

            if other_queued:
                label += f" · +{other_queued} other queued"
            return label

        if same_collection_loaded > 1:
            return f"{same_collection_loaded} {plural_noun} loaded"
        return f"{noun} loaded"

    return f"+{len(play_queue) - 1} more" if len(play_queue) > 1 else "only item"


def _same_youtube_playlist(item: Dict[str, Any], playlist_url: str) -> bool:
    return (
        isinstance(item, dict)
        and item.get("media_kind") == MEDIA_KIND_STREAM
        and str(item.get("stream_source_type") or "").strip().lower() == STREAM_SOURCE_YOUTUBE
        and _same_youtube_playlist_url(str(item.get("youtube_playlist_url") or "").strip(), str(playlist_url or "").strip())
    )


def _playlist_insert_index(playlist_url: str) -> int:
    """Keep rolling playlist items together, before unrelated queue items."""
    insert_at = 0
    for idx, item in enumerate(play_queue):
        if _same_youtube_playlist(item, playlist_url):
            insert_at = idx + 1
    return insert_at


def _playlist_future_count(playlist_url: str, after_index: int) -> int:
    count = 0
    for item in play_queue:
        if not _same_youtube_playlist(item, playlist_url):
            continue
        try:
            item_index = int(item.get("youtube_playlist_index") or 0)
        except Exception:
            item_index = 0
        if item_index > after_index:
            count += 1
    return count


def _playlist_highest_known_index(playlist_url: str, current_index: int) -> int:
    highest = max(1, int(current_index or 1))
    for item in play_queue:
        if not _same_youtube_playlist(item, playlist_url):
            continue
        try:
            highest = max(highest, int(item.get("youtube_playlist_index") or 0))
        except Exception:
            continue
    return highest


def queue_youtube_playlist_items(
    playlist_items: List[Dict[str, str]],
    *,
    added_by: str,
    stream_category: str = USER_STREAMS_CATEGORY,
    start_index: int = 0,
    playlist_url: str = "",
    insert_after_same_playlist: bool = False,
    auto_prefetch: bool = False,
) -> List[Dict[str, Any]]:
    queued: List[Dict[str, Any]] = []
    safe_start = max(0, int(start_index or 0))
    normalized_playlist_url = _normalize_youtube_playlist_url(playlist_url)

    for entry in playlist_items[safe_start:]:
        if not isinstance(entry, dict):
            continue

        item_url = str(entry.get("url") or "").strip()
        if not item_url:
            continue

        if not normalized_playlist_url:
            normalized_playlist_url = str(entry.get("playlist_url") or "").strip()

        item_name = _playlist_entry_stream_name(entry)
        item_category = _playlist_entry_stream_category(entry, stream_category)
        extra_fields = _playlist_extra_fields(entry, normalized_playlist_url)
        insert_at = _playlist_insert_index(normalized_playlist_url) if insert_after_same_playlist and normalized_playlist_url else None

        queued_item = add_stream_to_queue(
            item_name,
            item_url,
            added_by,
            item_category,
            STREAM_SOURCE_YOUTUBE,
            extra_fields=extra_fields,
            # Playlist items are intentionally metadata-buffered only here.
            # yt-dlp prefetch is scheduled later for the item being played and
            # the single next queued item, never for every item in the chunk.
            auto_prefetch=False,
            insert_at=insert_at,
        )
        queued.append(queued_item)

    return queued


async def _buffer_youtube_playlist_from_item(item: Dict[str, Any]) -> None:
    """Maintain a tiny rolling buffer for huge YouTube playlists.

    Only the next YOUTUBE_PLAYLIST_QUEUE_AHEAD items are kept in the queue. This
    avoids yt-dlp resolving dozens/hundreds of videos at once.
    """
    if not isinstance(item, dict):
        return

    playlist_url = str(item.get("youtube_playlist_url") or "").strip()
    if not playlist_url:
        return

    try:
        current_index = int(item.get("youtube_playlist_index") or 1)
    except Exception:
        current_index = 1

    future_count = _playlist_future_count(playlist_url, current_index)

    playlist_total = _playlist_item_total(item)
    if playlist_total > 0 and current_index + future_count >= playlist_total:
        # The queue already contains the last known future item for this playlist.
        # Avoid another lightweight playlist lookup just to rediscover EOF.
        return

    needed = max(0, YOUTUBE_PLAYLIST_QUEUE_AHEAD - future_count)
    if needed <= 0:
        return

    start_index = _playlist_highest_known_index(playlist_url, current_index) + 1

    try:
        new_items = await asyncio.to_thread(
            get_youtube_playlist_items,
            playlist_url,
            max_items=min(needed, YOUTUBE_PLAYLIST_CHUNK_SIZE),
            start_index=start_index,
        )
    except Exception as e:
        log.warning("[Playlist] Could not fetch next playlist item(s): %s", e)
        return

    if not new_items:
        log.info("[Playlist] No more playlist items found after index %d", current_index)
        return

    added_by = str(item.get("added_by") or "Auto")
    stream_category = str(item.get("stream_category") or USER_STREAMS_CATEGORY).strip() or USER_STREAMS_CATEGORY
    queued = queue_youtube_playlist_items(
        new_items,
        added_by=added_by,
        stream_category=stream_category,
        start_index=0,
        playlist_url=playlist_url,
        insert_after_same_playlist=True,
        auto_prefetch=False,
    )
    if queued:
        log.info("[Playlist] Buffered %d more item(s) from playlist", len(queued))
        await _update_panel_safe()


def schedule_youtube_playlist_buffer(item: Optional[Dict[str, Any]]) -> None:
    if not isinstance(item, dict) or not item.get("youtube_playlist_url"):
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = getattr(tv, "_loop", None)

    if loop is None:
        return

    loop.create_task(_buffer_youtube_playlist_from_item(dict(item)))


def _spotify_entry_stream_name(entry: Dict[str, Any], fallback: str = "Spotify Track") -> str:
    title = str(entry.get("display_title") or entry.get("title") or "").strip()
    if title:
        return title[:100]
    index = str(entry.get("index") or "").strip()
    if index:
        return f"Spotify Track {index}"
    return fallback


def _spotify_entry_stream_category(entry: Dict[str, Any], fallback: str = USER_STREAMS_CATEGORY) -> str:
    return (
        str(entry.get("artists") or "").strip()
        or str(entry.get("spotify_collection_name") or "").strip()
        or str(fallback or USER_STREAMS_CATEGORY).strip()
        or USER_STREAMS_CATEGORY
    )[:100]


def _spotify_collection_entry_index(entry: Dict[str, Any], fallback: int = 1) -> int:
    try:
        return max(1, int(str(entry.get("index") or entry.get("spotify_collection_index") or fallback).strip()))
    except Exception:
        return max(1, int(fallback or 1))


def _spotify_collection_entry_total(entry: Dict[str, Any], fallback: int = 0) -> int:
    for key in ("spotify_collection_total", "playlist_total", "total", "total_tracks"):
        try:
            value = int(str(entry.get(key) or "").strip())
        except Exception:
            continue
        if value > 0:
            return value
    try:
        return max(0, int(fallback or 0))
    except Exception:
        return 0


def _spotify_collection_item_total(item: Dict[str, Any]) -> int:
    for key in ("spotify_collection_total", "spotify_playlist_total", "spotify_album_total", "playlist_total", "total_tracks"):
        try:
            value = int(str(item.get(key) or "").strip())
        except Exception:
            continue
        if value > 0:
            return value
    return 0


def _spotify_collection_item_index(item: Dict[str, Any], fallback: int = 1) -> int:
    try:
        return max(1, int(str(item.get("spotify_collection_index") or item.get("spotify_playlist_index") or item.get("spotify_album_index") or fallback).strip()))
    except Exception:
        return max(1, int(fallback or 1))


def _spotify_collection_extra_fields(entry: Dict[str, Any], collection_url: str) -> Dict[str, Any]:
    item_index = _spotify_collection_entry_index(entry)
    collection_type = str(entry.get("spotify_collection_type") or ("album" if is_spotify_album_url(collection_url) else "playlist")).strip().lower()
    collection_name = str(entry.get("spotify_collection_name") or ("Spotify Album" if collection_type == "album" else "Spotify Playlist")).strip()
    collection_total = _spotify_collection_entry_total(entry)
    extra: Dict[str, Any] = {
        "spotify_collection_url": str(collection_url or entry.get("spotify_collection_url") or "").strip(),
        "spotify_collection_index": item_index,
        "spotify_collection_name": collection_name,
        "spotify_collection_type": collection_type,
        "spotify_collection_buffered_at": time.time(),
    }
    if collection_total > 0:
        extra["spotify_collection_total"] = collection_total

    if collection_type == "album":
        extra["spotify_album_url"] = extra["spotify_collection_url"]
        extra["spotify_album_index"] = item_index
        extra["spotify_album_name"] = collection_name
        if collection_total > 0:
            extra["spotify_album_total"] = collection_total
    else:
        extra["spotify_playlist_url"] = extra["spotify_collection_url"]
        extra["spotify_playlist_index"] = item_index
        extra["spotify_playlist_name"] = collection_name
        if collection_total > 0:
            extra["spotify_playlist_total"] = collection_total

    return extra


def _same_spotify_collection(item: Dict[str, Any], collection_url: str) -> bool:
    return (
        isinstance(item, dict)
        and item.get("media_kind") == MEDIA_KIND_STREAM
        and str(item.get("stream_source_type") or "").strip().lower() == STREAM_SOURCE_SPOTIFY
        and str(item.get("spotify_collection_url") or "").strip() == str(collection_url or "").strip()
    )


def _spotify_collection_insert_index(collection_url: str) -> int:
    insert_at = 0
    for idx, item in enumerate(play_queue):
        if _same_spotify_collection(item, collection_url):
            insert_at = idx + 1
    return insert_at


def _spotify_collection_future_count(collection_url: str, after_index: int) -> int:
    count = 0
    for item in play_queue:
        if not _same_spotify_collection(item, collection_url):
            continue
        try:
            item_index = int(item.get("spotify_collection_index") or 0)
        except Exception:
            item_index = 0
        if item_index > after_index:
            count += 1
    return count


def _spotify_collection_highest_known_index(collection_url: str, current_index: int) -> int:
    highest = max(1, int(current_index or 1))
    for item in play_queue:
        if not _same_spotify_collection(item, collection_url):
            continue
        try:
            highest = max(highest, int(item.get("spotify_collection_index") or 0))
        except Exception:
            continue
    return highest


def queue_spotify_collection_items(
    collection_items: List[Dict[str, Any]],
    *,
    added_by: str,
    stream_category: str = USER_STREAMS_CATEGORY,
    start_index: int = 0,
    collection_url: str = "",
    insert_after_same_collection: bool = False,
) -> List[Dict[str, Any]]:
    queued: List[Dict[str, Any]] = []
    safe_start = max(0, int(start_index or 0))
    normalized_collection_url = str(collection_url or "").strip()

    for entry in collection_items[safe_start:]:
        if not isinstance(entry, dict):
            continue

        item_url = str(entry.get("url") or entry.get("open_url") or "").strip()
        if not item_url:
            continue

        if not normalized_collection_url:
            normalized_collection_url = str(entry.get("spotify_collection_url") or "").strip()

        item_name = _spotify_entry_stream_name(entry)
        item_category = _spotify_entry_stream_category(entry, stream_category)
        extra_fields = _spotify_collection_extra_fields(entry, normalized_collection_url)
        insert_at = _spotify_collection_insert_index(normalized_collection_url) if insert_after_same_collection and normalized_collection_url else None

        queued_item = add_stream_to_queue(
            item_name,
            item_url,
            added_by,
            item_category,
            STREAM_SOURCE_SPOTIFY,
            extra_fields=extra_fields,
            auto_prefetch=True,
            insert_at=insert_at,
        )
        queued.append(queued_item)

    return queued


async def _buffer_spotify_collection_from_item(item: Dict[str, Any]) -> None:
    """Maintain a tiny rolling buffer for Spotify playlists/albums."""
    if not isinstance(item, dict):
        return

    collection_url = str(item.get("spotify_collection_url") or "").strip()
    if not collection_url:
        return

    try:
        current_index = int(item.get("spotify_collection_index") or 1)
    except Exception:
        current_index = 1

    future_count = _spotify_collection_future_count(collection_url, current_index)

    collection_total = _spotify_collection_item_total(item)
    if collection_total > 0 and current_index + future_count >= collection_total:
        # We already have everything after the current track that can exist for
        # this playlist/album, so do not hit Spotify again just to discover EOF.
        return

    needed = max(0, SPOTIFY_COLLECTION_QUEUE_AHEAD - future_count)
    if needed <= 0:
        return

    start_index = _spotify_collection_highest_known_index(collection_url, current_index) + 1

    try:
        new_items = await asyncio.to_thread(
            get_spotify_collection_items,
            collection_url,
            max_items=needed,
            start_index=start_index,
        )
    except Exception as e:
        log.warning("[Spotify Collection] Could not fetch next track(s): %s", e)
        return

    if not new_items:
        log.info("[Spotify Collection] No more tracks found after index %d", current_index)
        return

    added_by = str(item.get("added_by") or "Auto")
    stream_category = str(item.get("stream_category") or USER_STREAMS_CATEGORY).strip() or USER_STREAMS_CATEGORY
    queued = queue_spotify_collection_items(
        new_items,
        added_by=added_by,
        stream_category=stream_category,
        start_index=0,
        collection_url=collection_url,
        insert_after_same_collection=True,
    )
    if queued:
        log.info("[Spotify Collection] Buffered %d more track(s)", len(queued))
        await _update_panel_safe()


def schedule_spotify_collection_buffer(item: Optional[Dict[str, Any]]) -> None:
    if not isinstance(item, dict) or not item.get("spotify_collection_url"):
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = getattr(tv, "_loop", None)

    if loop is None:
        return

    loop.create_task(_buffer_spotify_collection_from_item(dict(item)))


def _schedule_delayed_youtube_playlist_prefetch_window(playlist_url: str, delay_seconds: float) -> None:
    """Disabled on purpose.

    Do not schedule delayed YouTube playable URL resolves. Those background
    yt-dlp calls can happen while VLC is already playing a video and can trip
    YouTube bot/cookie checks.
    """
    return


def schedule_playlist_prefetch_window(
    item: Optional[Dict[str, Any]],
    delay_seconds: Optional[float] = None,
) -> None:
    """Prefetch only safe non-YouTube playlist data.

    YouTube playlists are metadata-buffered only. Do not resolve future
    YouTube playable URLs in the background; that hidden yt-dlp request was
    what caused bot/cookie checks after the first video was already playing.

    Spotify lyrics/metadata prefetch stays enabled because it does not hit
    YouTube or yt-dlp.
    """
    if not isinstance(item, dict):
        return

    youtube_playlist_url = str(item.get("youtube_playlist_url") or "").strip()
    if youtube_playlist_url:
        # Intentionally no-op. Future YouTube playlist videos resolve only when
        # they become the item being played. Keeping this return here prevents
        # older UI callers from accidentally scheduling a delayed yt-dlp resolve.
        log.debug(
            "YouTube playlist playable prefetch suppressed for %s; future items resolve on playback",
            youtube_playlist_url,
        )

    spotify_collection_url = str(item.get("spotify_collection_url") or "").strip()
    if spotify_collection_url:
        same_collection_items = [
            queued_item for queued_item in play_queue
            if isinstance(queued_item, dict) and _same_spotify_collection(queued_item, spotify_collection_url)
        ]
        for queued_item in same_collection_items[:SPOTIFY_COLLECTION_QUEUE_AHEAD]:
            schedule_queue_stream_prefetch(queued_item)


def schedule_playlist_buffer(item: Optional[Dict[str, Any]]) -> None:
    schedule_youtube_playlist_buffer(item)
    schedule_spotify_collection_buffer(item)
    schedule_playlist_prefetch_window(item)


def _normalize_stream_item(item: dict) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict):
        return None

    name = str(item.get("name", "")).strip()
    url = str(item.get("url", "")).strip()
    if not name or not url:
        return None

    source_type = str(item.get("source_type", "")).strip().lower()
    if source_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE, STREAM_SOURCE_SPOTIFY} | gf2_media.SOURCES:
        if spotify_tools.is_spotify_url(url):
            source_type = STREAM_SOURCE_SPOTIFY
        elif yt_tools.is_youtube_url(url):
            source_type = STREAM_SOURCE_YOUTUBE
        else:
            source_type = STREAM_SOURCE_DIRECT

    normalized: Dict[str, Any] = {
        "name": name,
        "url": url,
        "source_type": source_type,
    }

    added_by = str(item.get("added_by", "")).strip()
    if added_by:
        normalized["added_by"] = added_by

    added_at = item.get("added_at")
    if isinstance(added_at, (int, float)):
        normalized["added_at"] = added_at

    return normalized


def load_streams_cache() -> None:
    global streams_cache
    stream_file = Path(STREAMS_FILE)

    if not stream_file.exists():
        alt = Path(__file__).with_name(STREAMS_FILE)
        stream_file = alt if alt.exists() else stream_file

    if not stream_file.exists():
        log.warning("Streams file not found: %s", STREAMS_FILE)
        streams_cache = {YOUTUBE_PLAYLISTS_CATEGORY: []}
        return

    try:
        with open(stream_file, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        log.warning("Could not load streams file '%s': %s", stream_file, e)
        streams_cache = {YOUTUBE_PLAYLISTS_CATEGORY: []}
        return

    result: Dict[str, List[Dict[str, Any]]] = {}
    if isinstance(raw, dict):
        for category, items in raw.items():
            if not isinstance(category, str) or not isinstance(items, list):
                continue

            parsed: List[Dict[str, Any]] = []
            for item in items:
                normalized = _normalize_stream_item(item)
                if normalized is not None:
                    parsed.append(normalized)

            if parsed:
                result[category] = parsed

    result.setdefault(YOUTUBE_PLAYLISTS_CATEGORY, [])
    streams_cache = result
    total_streams = sum(len(v) for v in streams_cache.values())
    log.info("Streams loaded — %d categories, %d total streams", len(streams_cache), total_streams)


def get_stream_categories() -> List[str]:
    return list(streams_cache.keys())


def get_streams(category: str) -> List[Dict[str, Any]]:
    return streams_cache.get(category, [])


def get_stream_by_name(category: str, stream_name: str) -> Optional[Dict[str, Any]]:
    for item in streams_cache.get(category, []):
        if item.get("name") == stream_name:
            return item
    return None


def _library_root_name(library: Dict[str, str], index: int = 1) -> str:
    name = str(library.get("name") or "").strip()
    if name:
        return name
    path = str(library.get("path") or "").strip()
    try:
        return Path(path).name or f"Library {index}"
    except Exception:
        return f"Library {index}"


def _path_is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except Exception:
        return False


def _library_requires_mount(library: Dict[str, Any]) -> bool:
    checker = getattr(platform_runtime, "library_requires_mount", None)
    if callable(checker):
        try:
            return bool(checker(library))
        except Exception:
            return False
    return bool(library.get("require_mount") or library.get("network") or library.get("network_drive"))




def _library_playback_url_base(library: Dict[str, Any]) -> str:
    getter = getattr(platform_runtime, "library_playback_url_base", None)
    if callable(getter):
        try:
            return str(getter(library) or "").strip()
        except Exception:
            return ""
    return str(library.get("playback_url_base") or "").strip() if isinstance(library, dict) else ""


def _url_join_path(base_url: str, relative_path: Path) -> str:
    base = str(base_url or "").strip()
    if not base:
        return ""
    if not base.endswith("/"):
        base += "/"

    # Quote each path component so spaces, #, ?, &, etc. do not break the URL.
    # Keep only normal URL-safe path characters unescaped.
    parts = []
    for part in relative_path.parts:
        if part in {"", "."}:
            continue
        parts.append(quote(str(part), safe="-._~!$&'()*+,;=:@"))

    return base + "/".join(parts)


def get_episode_playback_mrl(episode_path: Path) -> str:
    """Return the VLC media location for an episode.

    Normal local/network libraries return the filesystem path. Libraries with
    playback_url_base return a public/CDN URL built from the episode path
    relative to that library root. This keeps cloud-mounted files in normal show
    mode while letting playback use a domain/cache URL.
    """
    try:
        episode = Path(episode_path).expanduser()
    except Exception:
        return str(episode_path)

    matches: List[Tuple[int, str, Path, str]] = []
    for library in TV_LIBRARY_ROOTS:
        if not isinstance(library, dict):
            continue

        playback_url_base = _library_playback_url_base(library)
        if not playback_url_base:
            continue

        raw_path = str(library.get("path") or "").strip()
        if not raw_path:
            continue

        try:
            base = Path(raw_path).expanduser()
            relative = episode.relative_to(base)
        except Exception:
            continue

        matches.append((len(str(base)), playback_url_base, relative, str(base)))

    if not matches:
        return str(episode_path)

    # If libraries are nested, use the most specific matching root.
    matches.sort(key=lambda item: item[0], reverse=True)
    _length, playback_url_base, relative, base_text = matches[0]
    url = _url_join_path(playback_url_base, relative)
    if url:
        log.debug("Using URL playback for %s via %s", episode_path, base_text)
        return url

    return str(episode_path)

def _library_probe_status(library: Dict[str, Any]) -> Tuple[Path, str]:
    """Return (expanded_path, status) for a configured TV library root.

    status is intentionally small/stable so it can be compared over time.
    Network shares marked require_mount=True are considered unavailable when
    their Linux mount point is no longer mounted.
    """
    raw_path = str(library.get("path") or "").strip() if isinstance(library, dict) else ""
    base = Path(raw_path).expanduser() if raw_path else Path("")

    if not raw_path:
        return base, "missing_path"

    try:
        exists = base.exists()
    except OSError as e:
        return base, f"inaccessible:{getattr(e, 'errno', 'oserror')}"
    except Exception:
        return base, "inaccessible"

    if not exists:
        return base, "missing"

    try:
        if not base.is_dir():
            return base, "not_folder"
    except OSError as e:
        return base, f"inaccessible:{getattr(e, 'errno', 'oserror')}"
    except Exception:
        return base, "inaccessible"

    if _library_requires_mount(library):
        try:
            if not base.is_mount():
                return base, "not_mounted"
        except OSError as e:
            return base, f"mount_check_failed:{getattr(e, 'errno', 'oserror')}"
        except Exception:
            return base, "mount_check_failed"

    # Probe one directory read. This catches stale/offline SMB mounts that still
    # have a folder at /mnt/whatever but throw Host is down / I/O errors.
    try:
        with os.scandir(base) as it:
            next(it, None)
    except OSError as e:
        return base, f"inaccessible:{getattr(e, 'errno', 'oserror')}"
    except Exception:
        return base, "inaccessible"

    return base, "available"


def get_library_availability_signature(
    libraries: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Tuple[str, str, str, str], ...]:
    roots = libraries if isinstance(libraries, list) else platform_runtime.get_tv_library_roots()
    signature: List[Tuple[str, str, str, str]] = []

    for index, library in enumerate(roots, start=1):
        if not isinstance(library, dict):
            continue
        name = _library_root_name(library, index)
        base, status = _library_probe_status(library)
        mount_mode = "mount" if _library_requires_mount(library) else "normal"
        playback_mode = "url" if _library_playback_url_base(library) else "path"
        signature.append((name, str(base), f"{mount_mode}:{playback_mode}", status))

    return tuple(signature)


def refresh_libraries_if_changed(reason: str = "auto") -> bool:
    """Rescan shows when configured library roots appear/disappear.

    This lets network drives be removed from the Discord menus automatically
    when a Windows PC/NAS is turned off, and added back when the mount returns.
    Manual file changes inside an online library can still use Refresh Library.
    """
    global _library_availability_signature, _library_last_auto_refresh_at

    if not LIBRARY_AUTO_REFRESH_ENABLED:
        return False

    now = time.monotonic()
    if str(reason or "auto") == "auto":
        if now - _library_last_auto_refresh_at < LIBRARY_AUTO_REFRESH_SECONDS:
            return False
        _library_last_auto_refresh_at = now

    libraries = platform_runtime.get_tv_library_roots()
    signature = get_library_availability_signature(libraries)

    if not _library_availability_signature:
        _library_availability_signature = signature
        return False

    if signature == _library_availability_signature:
        return False

    log.info("TV library availability changed — refreshing library cache")
    log.info("Old library signature: %s", _library_availability_signature)
    log.info("New library signature: %s", signature)
    load_shows_cache()
    return True


def load_shows_cache() -> None:
    global shows_cache, show_folders_cache, show_library_cache
    global active_library_roots_cache, missing_library_roots_cache
    global TV_LIBRARY_ROOTS, TV_SHOWS_PATH, _library_availability_signature

    TV_LIBRARY_ROOTS = platform_runtime.get_tv_library_roots()
    if TV_LIBRARY_ROOTS:
        TV_SHOWS_PATH = str(TV_LIBRARY_ROOTS[0].get("path") or TV_SHOWS_PATH)

    result: Dict[str, List[Path]] = {}
    folders_by_show: Dict[str, List[Path]] = {}
    libraries_by_show: Dict[str, List[str]] = {}
    episode_keys_by_show: Dict[str, set[str]] = {}
    canonical_show_names: Dict[str, str] = {}
    active_roots: List[Dict[str, Any]] = []
    missing_roots: List[Dict[str, Any]] = []

    for index, library in enumerate(TV_LIBRARY_ROOTS, start=1):
        if not isinstance(library, dict):
            continue

        library_name = _library_root_name(library, index)
        library_path = str(library.get("path") or "").strip()
        if not library_path:
            continue

        base, status = _library_probe_status(library)
        require_mount = _library_requires_mount(library)
        playback_url_base = _library_playback_url_base(library)

        if status != "available":
            if status == "not_mounted":
                log.warning(
                    "TV library mount is not active: %s (%s). Marking it missing until the network drive is mounted again.",
                    library_name,
                    base,
                )
            elif status == "missing":
                log.warning("TV library path not found: %s (%s)", library_name, base)
            elif status == "not_folder":
                log.warning("TV library path is not a folder: %s (%s)", library_name, base)
            else:
                log.warning("TV library path is not available: %s (%s) [%s]", library_name, base, status)

            missing_item: Dict[str, Any] = {"name": library_name, "path": str(base), "status": status}
            if require_mount:
                missing_item["require_mount"] = True
            if playback_url_base:
                missing_item["playback_url_base"] = playback_url_base
            missing_roots.append(missing_item)
            continue

        try:
            show_folders = _iter_show_candidate_folders(base)
        except OSError as e:
            status = f"inaccessible:{getattr(e, 'errno', 'oserror')}"
            log.warning("Could not scan TV library '%s' at '%s': %s", library_name, base, e)
            missing_item = {"name": library_name, "path": str(base), "status": status}
            if require_mount:
                missing_item["require_mount"] = True
            if playback_url_base:
                missing_item["playback_url_base"] = playback_url_base
            missing_roots.append(missing_item)
            continue

        active_item: Dict[str, Any] = {"name": library_name, "path": str(base)}
        if require_mount:
            active_item["require_mount"] = True
        if playback_url_base:
            active_item["playback_url_base"] = playback_url_base
        active_roots.append(active_item)

        for folder in show_folders:
            try:
                episodes = collect_episodes(folder)
            except OSError as e:
                log.warning("Could not scan show folder '%s': %s", folder, e)
                continue

            if not episodes:
                continue

            raw_show_name = folder.name
            cleaned_show_name = _clean_show_display_name(raw_show_name)
            canonical_key = _show_canonical_key(cleaned_show_name)
            if not canonical_key:
                continue

            preferred_show_name = _preferred_show_display_name(cleaned_show_name, canonical_key)
            show_name = canonical_show_names.setdefault(canonical_key, preferred_show_name)
            existing_keys = episode_keys_by_show.setdefault(canonical_key, set())
            deduped_episodes: List[Path] = []
            skipped_duplicates = 0

            for episode in episodes:
                key = _episode_dedupe_key(episode, folder)
                if key in existing_keys:
                    skipped_duplicates += 1
                    continue
                existing_keys.add(key)
                deduped_episodes.append(episode)

            if skipped_duplicates:
                log.info(
                    "Skipped %d duplicate episode(s) for '%s' from library '%s'",
                    skipped_duplicates,
                    show_name,
                    library_name,
                )

            if not deduped_episodes:
                continue

            if show_name in result:
                log.info("Merging show folder '%s' into '%s' from library '%s'", raw_show_name, show_name, library_name)
            elif raw_show_name != show_name:
                log.info("Cleaned show folder '%s' to '%s' from library '%s'", raw_show_name, show_name, library_name)

            result.setdefault(show_name, []).extend(deduped_episodes)
            folders_by_show.setdefault(show_name, []).append(folder)
            libraries_by_show.setdefault(show_name, [])
            if library_name not in libraries_by_show[show_name]:
                libraries_by_show[show_name].append(library_name)

    sorted_result, sorted_folders_by_show, sorted_libraries_by_show = _sort_show_library_maps(
        result,
        folders_by_show,
        libraries_by_show,
    )

    shows_cache = sorted_result
    show_folders_cache = sorted_folders_by_show
    show_library_cache = sorted_libraries_by_show
    active_library_roots_cache = active_roots
    missing_library_roots_cache = missing_roots
    _library_availability_signature = get_library_availability_signature(TV_LIBRARY_ROOTS)

    total_eps = sum(len(v) for v in shows_cache.values())
    log.info(
        "Library loaded — %d shows, %d total episodes from %d active library root(s)",
        len(shows_cache),
        total_eps,
        len(active_library_roots_cache),
    )

    if active_library_roots_cache:
        log.info("Active TV libraries — %s", platform_runtime.format_library_roots_for_log(active_library_roots_cache))
    if missing_library_roots_cache:
        log.warning(
            "Missing TV libraries — %s",
            platform_runtime.format_library_roots_for_log(missing_library_roots_cache),
        )


def get_shows() -> Dict[str, List[Path]]:
    return shows_cache


def get_show_bookmark(show_name: str, episodes: List[Path]) -> Optional[Tuple[int, int]]:
    """Resolve a saved path against the show's current playlist."""
    bookmarks = _read_json_file(SHOW_BOOKMARKS_FILE, {})
    record = bookmarks.get(show_name) if isinstance(bookmarks, dict) else None
    if not isinstance(record, dict):
        return None
    path = record.get("episode_path")
    position_ms = record.get("position_ms")
    if not isinstance(path, str) or not path or type(position_ms) is not int or position_ms < 0:
        return None

    for index, episode in enumerate(episodes):
        if os.path.normcase(os.path.abspath(episode)) == path:
            try:
                return (index, position_ms) if episode.is_file() else None
            except OSError:
                return None
    return None


def get_browse_shows() -> dict:
    """Compose the browser without exposing remote records to local VLC lists."""
    result = dict(get_shows())
    episodes = online_catalog.catalog.episodes()
    if episodes:
        for name in list(result):
            if _show_canonical_key(name) == _show_canonical_key(online_catalog.SHOW_NAME):
                del result[name]
        result[online_catalog.SHOW_NAME] = episodes
    return dict(sorted(result.items(), key=lambda item: _natural_key(item[0])))


def queue_online_episode(identity: str, added_by: str) -> Dict[str, Any]:
    ep = online_catalog.catalog.get(identity)
    if not ep or not ep.get("url"):
        raise ValueError("This episode is unavailable on YouTube")
    return add_stream_to_queue(
        online_catalog.display(ep), ep["url"], added_by, online_catalog.SHOW_NAME, STREAM_SOURCE_YOUTUBE,
        extra_fields={"online_episode": online_catalog.catalog.context(identity)}, auto_prefetch=False,
    )


def library_path_summary() -> str:
    roots = active_library_roots_cache or [
        {"name": str(item.get("name") or "Library"), "path": str(item.get("path") or "")}
        for item in TV_LIBRARY_ROOTS
        if isinstance(item, dict) and str(item.get("path") or "").strip()
    ]

    if not roots:
        return TV_SHOWS_PATH

    if len(roots) == 1:
        return str(roots[0].get("path") or TV_SHOWS_PATH)

    return f"{len(roots)} TV libraries"


def library_stats() -> str:
    n_shows = len(shows_cache)
    n_eps = sum(len(v) for v in shows_cache.values())
    n_stream_categories = len(streams_cache)
    n_streams = sum(len(v) for v in streams_cache.values())
    n_libraries = len(active_library_roots_cache)
    library_label = "1 library" if n_libraries == 1 else f"{n_libraries} libraries"
    if missing_library_roots_cache:
        library_label += f" · {len(missing_library_roots_cache)} missing"
    return f"{n_shows} shows · {n_eps} episodes · {library_label} · {n_stream_categories} stream categories · {n_streams} streams"


def get_show_episode_index(show_name: str, episode_path: Path) -> int:
    episodes = shows_cache.get(show_name, [])
    try:
        return episodes.index(episode_path)
    except ValueError:
        return -1


SeasonEntry = Tuple[str, List[Path]]


def get_show_seasons(show_name: str) -> Tuple[List[SeasonEntry], List[Path]]:
    """Return cached season groups for a show without touching the filesystem.

    Older builds listed each show folder with ``iterdir()`` when a user clicked a
    show. On a friend's slow SMB/NAS share, that could hang the Discord component
    callback after the interaction was deferred, leaving the Show Browser sitting
    there forever. The library scan already cached every episode path, so the
    browser can infer seasons from those cached paths without doing any fresh NAS
    directory reads.
    """
    episodes = list(shows_cache.get(show_name, []))
    show_folders = list(show_folders_cache.get(show_name, []))

    if not show_folders:
        return [], episodes

    root_episodes: List[Path] = []
    season_order: List[str] = []
    season_map: Dict[str, List[Path]] = {}

    for ep in episodes:
        matched = False
        for show_folder in show_folders:
            try:
                relative = ep.relative_to(show_folder)
            except Exception:
                continue

            matched = True
            parts = relative.parts

            if len(parts) <= 1:
                root_episodes.append(ep)
                break

            season_name = str(parts[0] or "").strip()
            if not season_name:
                root_episodes.append(ep)
                break

            if season_name not in season_map:
                season_order.append(season_name)
                season_map[season_name] = []
            season_map[season_name].append(ep)
            break

        if not matched:
            # If a path no longer matches a cached show folder, keep it visible
            # instead of doing filesystem fallback checks that can block on NAS.
            root_episodes.append(ep)

    season_order.sort(key=_natural_key)
    seasons: List[SeasonEntry] = [(name, season_map[name]) for name in season_order if season_map.get(name)]
    return seasons, root_episodes


def format_ms(ms: int) -> str:
    if ms is None or ms < 0:
        return "--:--"

    total_sec = ms // 1000
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)

    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes:02}:{seconds:02}"


def progress_bar(current: int, total: int, size: int = PROGRESS_BAR_SIZE) -> str:
    if total <= 0 or current < 0:
        return "░" * size
    filled = max(0, min(size, round((current / total) * size)))
    return "█" * filled + "░" * (size - filled)


def _startup_restore_matches_saved_stream(category: str, stream_name: str, stream_url: str, source_type: str) -> bool:
    if stream_url.strip() == "":
        return False
    if stream_name or category:
        try:
            state = load_state()
        except Exception:
            return False

        saved_kind = str(state.get("media_kind") or "")
        saved_url = str(state.get("stream_original_url") or state.get("stream_url") or "").strip()
        saved_category = str(state.get("stream_category") or "").strip()
        saved_name = str(state.get("stream_name") or "").strip()
        saved_source = str(state.get("stream_source_type") or "").strip().lower()

        return (
            saved_kind == MEDIA_KIND_STREAM
            and saved_url == stream_url.strip()
            and saved_category == (category or "").strip()
            and saved_name == (stream_name or "").strip()
            and saved_source == (source_type or "").strip().lower()
            and self_check_stream_restore_startup_state()
        )
    return False


def self_check_stream_restore_startup_state() -> bool:
    return tv.current_show is None and tv.current_media_kind in {MEDIA_KIND_SHOW, MEDIA_KIND_STREAM}


_queue_prefetch_tasks: Dict[str, asyncio.Task] = {}
_youtube_queue_prefetch_lock: Optional[asyncio.Lock] = None
_youtube_queue_prefetch_last_started_at: float = 0.0
_youtube_prefetch_cooldown_until: float = 0.0
_playlist_prefetch_delay_tasks: Dict[str, asyncio.Task] = {}


def _is_youtube_auth_error_text(error_text: str) -> bool:
    value = str(error_text or "").lower()
    return (
        "sign in to confirm" in value
        or "not a bot" in value
        or "cookies-from-browser" in value
        or "use --cookies" in value
        or "authentication" in value
    )


def _youtube_prefetch_cooldown_remaining() -> float:
    return max(0.0, _youtube_prefetch_cooldown_until - time.monotonic())


def _set_youtube_prefetch_cooldown(error_text: str = "") -> None:
    global _youtube_prefetch_cooldown_until

    try:
        cooldown = max(0.0, float(YOUTUBE_PREFETCH_AUTH_COOLDOWN_SECONDS or 0.0))
    except Exception:
        cooldown = 300.0

    if cooldown <= 0.0:
        return

    _youtube_prefetch_cooldown_until = max(_youtube_prefetch_cooldown_until, time.monotonic() + cooldown)
    log.warning(
        "YouTube background prefetch paused for %.0fs after an auth/bot-check response%s",
        cooldown,
        f": {str(error_text)[:220]}" if error_text else "",
    )


def _get_youtube_queue_prefetch_lock() -> asyncio.Lock:
    global _youtube_queue_prefetch_lock

    if _youtube_queue_prefetch_lock is None:
        _youtube_queue_prefetch_lock = asyncio.Lock()
    return _youtube_queue_prefetch_lock


def _resolve_youtube_stream_url_with_metadata(
    original_url: str,
    source_type: str,
    stored_metadata: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Optional[str], Dict[str, str]]:
    """Resolve a YouTube URL while preserving playlist metadata as fallback.

    Newer yt_core versions can accept stored metadata from the playlist listing.
    Older ones only accept (url, source_type), so this wrapper calls the resolver
    once with metadata only when the resolver signature supports it, then merges
    the stored title/uploader back into the returned metadata.
    """
    stored_metadata = stored_metadata if isinstance(stored_metadata, dict) else {}

    metadata_kwarg = ""
    if stored_metadata:
        try:
            signature = inspect.signature(yt_tools.resolve_stream_url)
            parameters = signature.parameters
            accepts_kwargs = any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
            for candidate in ("existing_metadata", "stored_metadata", "playlist_metadata", "metadata"):
                if accepts_kwargs or candidate in parameters:
                    metadata_kwarg = candidate
                    break
        except (TypeError, ValueError):
            metadata_kwarg = ""

    if metadata_kwarg:
        resolved = yt_tools.resolve_stream_url(
            original_url,
            source_type,
            **{metadata_kwarg: dict(stored_metadata)},
        )
    else:
        resolved = yt_tools.resolve_stream_url(original_url, source_type)

    resolved_url, resolved_source_type, resolved_audio_url, stream_metadata = resolved
    merged_metadata = _merge_youtube_metadata(stream_metadata, stored_metadata)
    return resolved_url, resolved_source_type, resolved_audio_url, merged_metadata


def _apply_youtube_http_headers_to_vlc_media(media: Any, stream_metadata: Optional[Dict[str, str]]) -> None:
    """Apply yt-dlp's selected-format HTTP request context to VLC.

    VLC exposes dedicated inherited options for User-Agent and referrer.  yt.py
    preserves the complete selected-format header dictionaries in metadata; this
    helper applies the parts VLC can safely inherit for both the primary video
    request and the input-slave audio request.
    """
    if media is None or not isinstance(stream_metadata, dict):
        return

    extractor = getattr(yt_tools, "extract_playback_http_headers", None)
    if not callable(extractor):
        return

    try:
        video_headers, audio_headers = extractor(stream_metadata)
    except Exception as e:
        log.debug("Could not decode yt-dlp playback headers: %s", e)
        return

    def header(headers: Dict[str, str], name: str) -> str:
        wanted = name.lower()
        for key, value in (headers or {}).items():
            if str(key).strip().lower() == wanted:
                return str(value or "").strip()
        return ""

    user_agent = header(video_headers, "User-Agent") or header(audio_headers, "User-Agent")
    referrer = (
        header(video_headers, "Referer")
        or header(video_headers, "Referrer")
        or header(audio_headers, "Referer")
        or header(audio_headers, "Referrer")
    )

    if user_agent:
        media.add_option(f":http-user-agent={user_agent}")
    if referrer:
        media.add_option(f":http-referrer={referrer}")

    if video_headers or audio_headers:
        log.info(
            "Applied yt-dlp HTTP context to VLC%s%s",
            " (User-Agent)" if user_agent else "",
            " (Referrer)" if referrer else "",
        )

    # VLC's input-slave inherits the media HTTP settings rather than accepting a
    # second independent header dictionary. Warn only when the selected formats
    # disagree on the two headers VLC can directly consume.
    video_ua = header(video_headers, "User-Agent")
    audio_ua = header(audio_headers, "User-Agent")
    video_ref = header(video_headers, "Referer") or header(video_headers, "Referrer")
    audio_ref = header(audio_headers, "Referer") or header(audio_headers, "Referrer")
    if (video_ua and audio_ua and video_ua != audio_ua) or (video_ref and audio_ref and video_ref != audio_ref):
        log.warning("YouTube video/audio formats returned different VLC HTTP context; primary video headers will be used")


async def _resolve_youtube_queue_prefetch_throttled(
    original_url: str,
    source_type: str,
    stored_metadata: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Optional[str], Dict[str, str]]:
    """Resolve queued YouTube streams one at a time.

    Playlist saving and playlist expansion should stay lightweight. The heavy
    yt-dlp resolve step is kept sequential so queued playlist prefetches do not
    run several yt-dlp processes at once while the currently selected video is
    also starting.
    """
    global _youtube_queue_prefetch_last_started_at

    async with _get_youtube_queue_prefetch_lock():
        spacing = max(0.0, float(YOUTUBE_QUEUE_PREFETCH_SPACING_SECONDS or 0.0))
        if spacing > 0:
            elapsed = time.monotonic() - _youtube_queue_prefetch_last_started_at
            if 0 <= elapsed < spacing:
                await asyncio.sleep(spacing - elapsed)

        _youtube_queue_prefetch_last_started_at = time.monotonic()
        return await asyncio.to_thread(
            _resolve_youtube_stream_url_with_metadata,
            original_url,
            source_type,
            stored_metadata,
        )


def cancel_queue_prefetch_tasks() -> None:
    """Cancel any queued YouTube/Spotify prefetch tasks."""
    for queue_id, task in list(_queue_prefetch_tasks.items()):
        try:
            if task is not None and not task.done():
                task.cancel()
        except Exception:
            pass
        finally:
            _queue_prefetch_tasks.pop(queue_id, None)

    for task_key, task in list(_playlist_prefetch_delay_tasks.items()):
        try:
            if task is not None and not task.done():
                task.cancel()
        except Exception:
            pass
        finally:
            _playlist_prefetch_delay_tasks.pop(task_key, None)


def clear_queue(cancel_prefetch: bool = True) -> None:
    """Clear the saved play queue and optionally cancel all prefetch work."""
    global play_queue

    if cancel_prefetch:
        cancel_queue_prefetch_tasks()

    if play_queue:
        log.info("TV queue cleared — %d item(s) removed", len(play_queue))

    play_queue = []
    save_queue()


def truncate_stream_title(name: str, limit: int = STREAM_TITLE_PANEL_LIMIT) -> str:
    value = str(name or "").strip()
    if not value:
        return "Unknown"
    if len(value) <= limit:
        return value
    return value[:limit].rstrip()


def _get_queue_item_by_id(queue_id: str) -> Optional[Dict[str, Any]]:
    for item in play_queue:
        if isinstance(item, dict) and str(item.get("queue_id") or "") == queue_id:
            return item
    return None


def _consume_prefetched_stream_data(item: Dict[str, Any]) -> Optional[Tuple[str, str, Optional[str], Dict[str, str]]]:
    return yt_tools.consume_prefetched_stream_data(
        item,
        default_source_type=STREAM_SOURCE_DIRECT,
    )


def _apply_prefetched_stream_result(queue_id: str, resolved: Tuple[str, str, Optional[str], Dict[str, str]]) -> bool:
    item = _get_queue_item_by_id(queue_id)
    if item is None:
        return False

    if yt_tools.apply_prefetched_stream_result_to_item(item, resolved):
        save_queue()
        return True

    return False


def _apply_prefetch_error(queue_id: str, error_text: str) -> bool:
    item = _get_queue_item_by_id(queue_id)
    if item is None:
        return False

    if yt_tools.apply_prefetch_error_to_item(item, error_text):
        save_queue()
        return True

    return False


def _json_safe_lyrics_lines(lyrics: Any) -> List[Dict[str, Any]]:
    return spotify_tools.normalize_lyrics_lines(lyrics)


def _consume_prefetched_spotify_data(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return spotify_tools.consume_prefetched_spotify_data(
        item,
        stream_source_spotify=STREAM_SOURCE_SPOTIFY,
    )


def _resolve_spotify_prefetch_data(original_url: str, fallback_name: str = "") -> Dict[str, Any]:
    return spotify_tools.prepare_spotify_prefetch_data(
        original_url,
        fallback_name,
        karaoke_enabled=KARAOKE_ENABLED,
    )


def _apply_prefetched_spotify_result(queue_id: str, resolved: Dict[str, Any]) -> bool:
    item = _get_queue_item_by_id(queue_id)
    if item is None:
        return False

    if spotify_tools.apply_prefetched_spotify_result_to_item(item, resolved):
        save_queue()
        return True

    return False


def _apply_spotify_prefetch_error(queue_id: str, error_text: str) -> bool:
    item = _get_queue_item_by_id(queue_id)
    if item is None:
        return False

    if spotify_tools.apply_spotify_prefetch_error_to_item(item, error_text):
        save_queue()
        return True

    return False


async def _prefetch_queued_spotify(queue_id: str) -> None:
    item = _get_queue_item_by_id(queue_id)
    if item is None:
        return

    source_type = str(item.get("stream_source_type") or "").strip().lower()
    original_url = str(item.get("stream_original_url") or item.get("stream_url") or "").strip()
    if source_type != STREAM_SOURCE_SPOTIFY or not original_url:
        return

    item["spotify_prefetch_status"] = "resolving"
    item["prefetch_status"] = "resolving"
    save_queue()

    try:
        fallback_name = str(item.get("stream_name") or "Spotify Track")
        resolved = await asyncio.to_thread(_resolve_spotify_prefetch_data, original_url, fallback_name)
    except Exception as e:
        log.warning("[Spotify Prefetch] Failed for %s: %s", original_url, e)
        _apply_spotify_prefetch_error(queue_id, str(e))
        return
    finally:
        _queue_prefetch_tasks.pop(queue_id, None)

    if _apply_prefetched_spotify_result(queue_id, resolved):
        lyric_count = len(_json_safe_lyrics_lines(resolved.get("lyrics")))
        log.info("[Spotify Prefetch] Ready: %s (%d lyric line(s))", original_url, lyric_count)


async def _prefetch_queued_stream(queue_id: str) -> None:
    item = _get_queue_item_by_id(queue_id)
    if item is None:
        return

    source_type = str(item.get("stream_source_type") or "").strip().lower()
    original_url = str(item.get("stream_original_url") or item.get("stream_url") or "").strip()
    if source_type != STREAM_SOURCE_YOUTUBE or not original_url:
        return

    item["prefetch_status"] = "resolving"
    save_queue()

    try:
        stored_metadata = _youtube_metadata_from_queue_item(item)
        resolved = await _resolve_youtube_queue_prefetch_throttled(original_url, source_type, stored_metadata)
    except Exception as e:
        error_text = str(e)
        log.warning("[Queue Prefetch] Failed for %s: %s", original_url, e)
        if _is_youtube_auth_error_text(error_text):
            _set_youtube_prefetch_cooldown(error_text)
        _apply_prefetch_error(queue_id, error_text)
        return
    finally:
        _queue_prefetch_tasks.pop(queue_id, None)

    if _apply_prefetched_stream_result(queue_id, resolved):
        log.info("[Queue Prefetch] Ready: %s", original_url)


def schedule_queue_stream_prefetch(
    item: Optional[Dict[str, Any]],
    *,
    allow_youtube_background_prefetch: bool = False,
) -> None:
    if not isinstance(item, dict):
        return

    queue_id = str(item.get("queue_id") or "").strip()
    source_type = str(item.get("stream_source_type") or "").strip().lower()
    if not queue_id or source_type not in {STREAM_SOURCE_YOUTUBE, STREAM_SOURCE_SPOTIFY}:
        return

    if source_type == STREAM_SOURCE_YOUTUBE:
        if _consume_prefetched_stream_data(item) is not None:
            item["prefetch_status"] = "ready"
            save_queue()
            return

        if not (allow_youtube_background_prefetch and YOUTUBE_BACKGROUND_PREFETCH_ENABLED):
            # No hidden yt-dlp jobs. YouTube resolves inside play_stream() only
            # when the item is actually being played.
            if str(item.get("prefetch_status") or "").strip().lower() == "resolving":
                item["prefetch_status"] = "pending"
                save_queue()
            return

        remaining_cooldown = _youtube_prefetch_cooldown_remaining()
        if remaining_cooldown > 0.0:
            log.info(
                "Skipping YouTube background prefetch for %.0fs because YouTube is in auth/bot-check cooldown",
                remaining_cooldown,
            )
            return

        playlist_url = str(item.get("youtube_playlist_url") or "").strip()
        if playlist_url:
            same_playlist_items = [
                queued_item for queued_item in play_queue
                if isinstance(queued_item, dict) and _same_youtube_playlist(queued_item, playlist_url)
            ]
            allowed_ids = {
                str(queued_item.get("queue_id") or "")
                for queued_item in same_playlist_items[:YOUTUBE_PLAYLIST_QUEUE_AHEAD]
            }
            if queue_id not in allowed_ids:
                # Playlist items after the rolling buffer stay pending until the
                # player advances and the buffer moves forward.
                return

    elif source_type == STREAM_SOURCE_SPOTIFY:
        collection_url = str(item.get("spotify_collection_url") or "").strip()
        if collection_url:
            same_collection_items = [
                queued_item for queued_item in play_queue
                if isinstance(queued_item, dict) and _same_spotify_collection(queued_item, collection_url)
            ]
            allowed_ids = {
                str(queued_item.get("queue_id") or "")
                for queued_item in same_collection_items[:SPOTIFY_COLLECTION_QUEUE_AHEAD]
            }
            if queue_id not in allowed_ids:
                return

        spotify_status = str(item.get("spotify_prefetch_status") or item.get("prefetch_status") or "").strip().lower()
        spotify_prefetched = _consume_prefetched_spotify_data(item)
        if spotify_status in {"ready", "no_lyrics"} and spotify_prefetched is not None:
            item["prefetch_status"] = spotify_status
            save_queue()
            return

    if queue_id in _queue_prefetch_tasks and not _queue_prefetch_tasks[queue_id].done():
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = getattr(tv, "_loop", None)

    if loop is None:
        return

    if source_type == STREAM_SOURCE_SPOTIFY:
        task = loop.create_task(_prefetch_queued_spotify(queue_id))
    else:
        task = loop.create_task(_prefetch_queued_stream(queue_id))

    _queue_prefetch_tasks[queue_id] = task


def schedule_prefetch_for_existing_queue() -> None:
    """Restore-time prefetch should be lazy, not a queue-wide yt-dlp burst.

    Only the actual next stream in the queue is eligible. Playlist advancement
    will schedule the next one-item window as playback moves forward.
    """
    if not play_queue:
        return

    first_item = play_queue[0]
    if isinstance(first_item, dict) and first_item.get("media_kind") == MEDIA_KIND_STREAM:
        schedule_queue_stream_prefetch(first_item)


_YOUTUBE_LOCAL_IPV4_CACHE: Optional[str] = None


def _get_local_ipv4_for_youtube() -> str:
    """Return the IPv4 address FFmpeg should bind for YouTube HTTP inputs.

    yt-dlp is forced to IPv4 so YouTube signs the GoogleVideo URL for the
    machine's IPv4 egress. Binding FFmpeg's nested TCP connection to an IPv4
    local address keeps the follow-up media request on the same address family.
    """
    global _YOUTUBE_LOCAL_IPV4_CACHE

    cached = str(_YOUTUBE_LOCAL_IPV4_CACHE or "").strip()
    if cached:
        return cached

    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # UDP connect chooses the outbound interface without sending traffic.
        sock.connect(("8.8.8.8", 53))
        value = str(sock.getsockname()[0] or "").strip()
        if value and value != "0.0.0.0":
            _YOUTUBE_LOCAL_IPV4_CACHE = value
            return value
    except Exception:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    return ""


player_lock = asyncio.Lock()


class TVPlayer:
    def __init__(self) -> None:
        self.instance: Optional[vlc.Instance] = None
        self.player = None
        self.list_player = None
        self._vlc_lock = threading.RLock()
        self.current_show: Optional[str] = None
        self.current_media_kind: str = MEDIA_KIND_SHOW
        self.last_local_episode: Optional[Tuple[str, str]] = None
        self.current_stream_category: Optional[str] = None
        self.current_stream_name: Optional[str] = None
        self.current_stream_title: Optional[str] = None
        self.current_stream_uploader: Optional[str] = None
        self.current_stream_url: Optional[str] = None
        self.current_stream_original_url: Optional[str] = None
        self.current_stream_source_type: str = STREAM_SOURCE_DIRECT
        self.resume_show_name: Optional[str] = None
        self.resume_episode_index: int = 0
        self.resume_episode_path: Optional[str] = None
        self._restoring_interrupted_show = False
        self.resume_position_ms: int = 0
        self.resume_shuffle_mode: str = SHUFFLE_OFF
        self.current_online_episode: Optional[Dict[str, str]] = None
        self.resume_online_episode: Optional[Dict[str, Any]] = None
        self.online_continuation_paused = False
        self._online_transition_lock = asyncio.Lock()
        self.episodes: List[Path] = []
        self.current_index: int = 0
        self.shuffle_mode: str = SHUFFLE_OFF
        self.shuffle_last: Optional[str] = None
        self.gf3_session = None
        self.gf3_notice = ""
        self._gf3_tasks = set()
        self.gf2_replay: Optional[gf2_media.Replay] = None
        self._stream_handoff_token: Optional[int] = None
        self.last_error: Optional[str] = None
        self._fullscreen_task: Optional[asyncio.Task] = None
        self._last_nav_time: float = 0.0
        self._last_saved_position_ms: int = -1
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._vlc_advanced: bool = False
        self._session_volumes = {"local": VLC_DEFAULT_VOLUME, "stream": VLC_DEFAULT_VOLUME}
        self._audio_filter_active = False
        self._stream_gain = StreamGain()
        if self._stream_gain.available:
            self._stream_gain.enable_discovery()
        self._reported_filter_unavailable = False
        self._normalization_checked_token = None
        self._normalization_failed_token = None
        self._youtube_status = {}
        self._caption_key = None
        self._caption_task = None
        self._caption_directory = None
        self._caption_file = None
        self._volume_checked_token = None
        self._subtitles = Subtitles()
        self._subtitles_pending = False
        self._subtitles_dirty = False
        self._overlay_metadata = {}
        self._last_volume_reapply_time: float = 0.0
        self._last_pos_save_time: float = 0.0
        self._last_playing_evt_time: float = 0.0
        self._last_panel_progress_update_time: float = 0.0
        self._panel_progress_task: Optional[Any] = None
        self._panel_progress_token: int = 0
        self._started_playback: bool = False
        self._audio_check_generation = 0
        self._audio_check_task = None
        self._audio_check_complete = False
        self._playback_token: int = 0
        self._rumble_request = 0
        self._rumble_startup_token = None
        self.rumble_loading = False
        self._stremio_completion_token: Optional[int] = None
        self._last_error_handled_token: int = -1
        self._local_error_attempts: Dict[str, Tuple[int, float]] = {}
        self._local_failed_until: Dict[str, float] = {}
        self._local_error_stable_task: Optional[Any] = None
        self._restore_task: Optional[asyncio.Task] = None
        self._stream_started_at: float = 0.0
        self._ignore_stream_end_until: float = 0.0
        self._stream_start_watchdog_task: Optional[Any] = None
        self._youtube_startup_retry_count: int = 0
        self._youtube_startup_retry_url: str = ""
        self._youtube_remux_process: Optional[subprocess.Popen] = None
        self._youtube_remux_server: Optional[ThreadingHTTPServer] = None
        self._youtube_remux_server_thread: Optional[threading.Thread] = None
        self._youtube_remux_stderr_thread: Optional[threading.Thread] = None
        self._youtube_remux_url: str = ""
        self._youtube_retained_stream = None
        self._youtube_retired_streams = []
        self._backward_seek_generation = 0
        self._backward_seek_pending = False
        self._backward_seek_failed = False
        self._spotify_browser_info = None
        self._spotify_end_task: Optional[Any] = None
        self._spotify_duration_ms: int = 0
        self._spotify_started_at: float = 0.0
        self._pending_spotify_audio_start_url: str = ""
        self._pending_spotify_audio_started_at: float = 0.0
        self._force_fresh_spotify_audio_on_next_start: bool = False
        self._introdb_skip_task: Optional[Any] = None
        self._introdb_skip_token: int = 0
        self._introdb_current_key: str = ""
        self._introdb_skipped_segment_keys: set[str] = set()
        self._recreate_player(stream_mode=False)

    def _switch_online_context(self, context=None) -> None:
        if context:
            self.current_online_episode = dict(context)
            self.resume_online_episode = None
            self.online_continuation_paused = False
        elif self.current_online_episode:
            self.resume_online_episode = {
                "context": dict(self.current_online_episode), "position_ms": max(0, self.get_time_ms())
            }
            self.current_online_episode = None
            self.online_continuation_paused = False

    async def play_online_episode(self, context: Dict[str, str], *, position_ms=0, user="Auto", trigger="selected") -> bool:
        if not isinstance(context, dict) or context.get("show_id") != online_catalog.SHOW_ID:
            raise ValueError("Unknown online show")
        ep = online_catalog.catalog.get(context.get("episode_id", ""))
        if not ep or not ep.get("url"):
            raise ValueError("This episode is unavailable on YouTube")
        context = online_catalog.catalog.context(ep["id"])
        title = online_catalog.display(ep)
        async with player_lock:
            self.begin_stream_loading(online_catalog.SHOW_NAME, title, ep["url"], STREAM_SOURCE_YOUTUBE, context)
        request_token = self._playback_token
        await _update_panel_safe()
        try:
            async with player_lock:
                # Another interaction may have replaced the loading item while the panel updated.
                if self.current_online_episode != context or self._playback_token != request_token:
                    return False
                await asyncio.to_thread(
                    self.play_stream, online_catalog.SHOW_NAME, title, ep["url"], STREAM_SOURCE_YOUTUBE,
                    None, None, {"title": title, "uploader": "Hell's Kitchen"}, False, context,
                )
                if self.last_error:
                    raise RuntimeError(self.last_error)
                if position_ms > 0:
                    self.restore_position(position_ms)
        except Exception as exc:
            self.online_continuation_paused = True
            self.last_error = f"YouTube episode could not start: {exc}. Select an episode or press Next to retry."
            save_state(self)
            await _update_panel_safe()
            raise
        log_history(online_catalog.SHOW_NAME, title, ep["number"] - 1, trigger, user=user,
                    stream_url=ep["url"], stream_original_url=ep["url"], stream_source_type=STREAM_SOURCE_YOUTUBE,
                    stream_category=online_catalog.SHOW_NAME, online_episode=context)
        return True

    async def advance_online_episode(self, direction=1, *, expected_token=None) -> bool:
        async with self._online_transition_lock:
            if expected_token is not None and expected_token != self._playback_token:
                return False
            context = self.current_online_episode
            if not context:
                return False
            following = online_catalog.catalog.adjacent(context["episode_id"], direction)
            if direction > 0 and play_queue:
                # Temporary streams resume at the following episode after this one ended.
                self.current_online_episode = None
                self.resume_online_episode = ({"context": online_catalog.catalog.context(following["id"]), "position_ms": 0}
                                              if following else None)
                if await self._play_next_queue_item():
                    return True
            if following:
                try:
                    return await self.play_online_episode(online_catalog.catalog.context(following["id"]), trigger="auto:ended" if expected_token is not None else "skipped")
                except Exception:
                    return False  # Never cascade through the catalog on network/authentication failures.
            if direction > 0:
                await self.stop_everything(clear_queue_items=False)
            return False

    def get_started_local_episode(self) -> Optional[Tuple[str, Path]]:
        if self.current_media_kind != MEDIA_KIND_SHOW:
            return None
        with self._vlc_lock:
            if (self.current_media_kind != MEDIA_KIND_SHOW or not self._started_playback
                    or not self.current_show or self.player is None):
                return None
            try:
                if self.player.get_state() not in (vlc.State.Playing, vlc.State.Paused, vlc.State.Ended):
                    return None
                index = self.get_actual_ep_index()
                if 0 <= index < len(self.episodes):
                    return self.current_show, self.episodes[index]
            except Exception:
                return None
        return None

    def _save_current_show_bookmark(self) -> None:
        if self.current_media_kind != MEDIA_KIND_SHOW or not self.current_show:
            return
        if not self._started_playback or (self._restore_task and not self._restore_task.done()):
            return

        try:
            with self._vlc_lock:
                if self.player is None:
                    return
                index = self.get_actual_ep_index()
                if index < 0:
                    return
                state = self.player.get_state()
                if state == vlc.State.Ended:
                    position_ms = 0
                elif state in (vlc.State.Playing, vlc.State.Paused):
                    position_ms = self.player.get_time()
                else:
                    return
                if position_ms < 0 or self.get_actual_ep_index() != index:
                    return
                self.last_local_episode = (self.current_show, str(self.episodes[index]))
                if state == vlc.State.Ended:
                    index += 1

            path = SHOW_BOOKMARKS_FILE
            with _json_lock_for(path):
                bookmarks = _read_json_file(path, {})
                if not isinstance(bookmarks, dict):
                    bookmarks = {}
                if index < len(self.episodes):
                    record = {
                        "episode_path": os.path.normcase(os.path.abspath(self.episodes[index])),
                        "position_ms": position_ms,
                    }
                    if bookmarks.get(self.current_show) == record:
                        return
                    bookmarks[self.current_show] = record
                elif bookmarks.pop(self.current_show, None) is None:
                    return
                _atomic_write_json(path, bookmarks)
        except Exception as e:
            log.warning("Could not save bookmark for '%s': %s", self.current_show, e)

    def _capture_resume_from_current_show(self) -> None:
        if self.current_media_kind != MEDIA_KIND_SHOW or not self.current_show or not self.episodes:
            return

        with self._vlc_lock:
            if self.player is not None and self.player.get_state() == vlc.State.Playing:
                self.player.set_pause(1)
            actual_index = self.get_actual_ep_index()
            episode_index = actual_index if actual_index >= 0 else self.current_index
            episode_index = max(0, min(episode_index, len(self.episodes) - 1))
            position_ms = self.get_time_ms() if actual_index >= 0 else 0

        self._save_current_show_bookmark()
        self.resume_show_name = self.current_show
        self.resume_episode_index = episode_index
        self.resume_episode_path = self._episode_error_key(self.episodes[episode_index])
        self.resume_position_ms = max(0, position_ms)
        self.resume_shuffle_mode = self.shuffle_mode if self.shuffle_mode in VALID_SHUFFLE_MODES else SHUFFLE_OFF

    def _clear_resume_state(self) -> None:
        self.resume_show_name = None
        self.resume_episode_index = 0
        self.resume_episode_path = None
        self.resume_position_ms = 0
        self.resume_shuffle_mode = SHUFFLE_OFF

    def _cancel_pending_ui_tasks(self) -> None:
        self._backward_seek_generation += 1
        self._backward_seek_pending = False
        self._cancel_audio_selection()
        for task_name in ("_fullscreen_task", "_restore_task", "_panel_progress_task"):
            task = getattr(self, task_name, None)
            if task is not None:
                try:
                    if hasattr(task, "cancel") and not task.done():
                        task.cancel()
                except Exception:
                    pass
            setattr(self, task_name, None)

    def _cancel_local_error_stable_reset(self) -> None:
        task = self._local_error_stable_task
        self._local_error_stable_task = None
        if task is not None:
            try:
                if hasattr(task, "done") and not task.done():
                    task.cancel()
                elif hasattr(task, "cancel"):
                    task.cancel()
            except Exception:
                pass

    def _cancel_audio_selection(self) -> None:
        self._audio_check_generation += 1
        self._audio_check_complete = False
        task = self._audio_check_task
        self._audio_check_task = None
        if task is not None:
            try:
                if isinstance(task, asyncio.Task):
                    task.get_loop().call_soon_threadsafe(task.cancel)
                else:
                    task.cancel()
            except RuntimeError:
                pass

    def _schedule_audio_selection(self) -> None:
        if self.current_media_kind not in {MEDIA_KIND_SHOW, MEDIA_KIND_STREAM} or self._audio_check_complete:
            return
        if self._audio_check_task is not None and not self._audio_check_task.done():
            return
        generation = self._audio_check_generation
        coro = self._select_english_audio(generation)
        try:
            loop = self._loop
            if loop and loop.is_running():
                self._audio_check_task = asyncio.run_coroutine_threadsafe(coro, loop)
            else:
                self._audio_check_task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()

    def _try_english_audio(self, generation: int, expected_mrl: str):
        """Native calls run on a worker, never a Discord or VLC callback thread."""
        with self._vlc_lock, contextlib.ExitStack() as resources:
            if generation != self._audio_check_generation or self.current_media_kind not in {MEDIA_KIND_SHOW, MEDIA_KIND_STREAM} or self.player is None:
                return "stale", expected_mrl
            media = self.player.get_media()
            if media is None:
                return "pending", expected_mrl
            resources.callback(media.release)
            mrl = audio_tracks.text(media.get_mrl())
            if not mrl:
                return "pending", expected_mrl
            if expected_mrl and expected_mrl != mrl:
                return "stale", expected_mrl
            tracks = audio_tracks.read_tracks(vlc, media, self.player)
            current_id = self.player.audio_get_track()
            english_enabled = settings.english_audio
            selected = (audio_tracks.choose_english(tracks, current_id) if english_enabled
                        else next((track for track in tracks if track.id >= 0), None))
            preference = "English" if english_enabled else "first available"
            if selected is None:
                return "pending", mrl
            if generation != self._audio_check_generation or self.current_media_kind not in {MEDIA_KIND_SHOW, MEDIA_KIND_STREAM}:
                return "stale", mrl
            current_media = self.player.get_media()
            if current_media is not None:
                resources.callback(current_media.release)
            if current_media is None or audio_tracks.text(current_media.get_mrl()) != mrl:
                return "stale", mrl
            if selected.id == current_id:
                log.info("[Audio] %s audio already selected: track %s (%s)", preference, selected.id, selected.label or selected.language)
                return "selected", mrl
            if self.player.audio_set_track(selected.id) == 0:
                log.info("[Audio] Selected %s audio track %s (%s)", preference, selected.id, selected.label or selected.language)
                return "selected", mrl
            return "rejected", mrl

    async def _select_english_audio(self, generation: int) -> None:
        mrl = ""
        last_error = ""
        for attempt in range(20):
            if generation != self._audio_check_generation or self.current_media_kind not in {MEDIA_KIND_SHOW, MEDIA_KIND_STREAM}:
                return
            try:
                result, mrl = await asyncio.to_thread(self._try_english_audio, generation, mrl)
            except Exception as exc:
                last_error = str(exc)
                result = "pending"
            if result == "stale":
                return
            if result == "selected":
                if generation == self._audio_check_generation:
                    self._audio_check_complete = True
                return
            if result == "rejected":
                last_error = "VLC rejected the audio preference change"
            if attempt < 19:
                await asyncio.sleep(0.5)
        if generation == self._audio_check_generation and self.current_media_kind in {MEDIA_KIND_SHOW, MEDIA_KIND_STREAM}:
            self._audio_check_complete = True
            log.info("[Audio] Keeping existing audio: %s", last_error or "no matching audio track became available")

    def _begin_playback_attempt(self, *, reuse_token: bool = False) -> int:
        """Start a new media attempt and invalidate stale VLC error callbacks."""
        self._cancel_local_error_stable_reset()
        self._cancel_audio_selection()
        if self._restore_task and not self._restore_task.done():
            self._restore_task.cancel()
        self._restore_task = None
        if not reuse_token:
            self._playback_token += 1
        self._backward_seek_generation += 1
        self._backward_seek_pending = False
        self._backward_seek_failed = False
        self._bind_terminal_events()
        self._last_error_handled_token = -1
        self._started_playback = False
        self._dispatch(self._sync_youtube_caption_job(), "caption playback change")
        return self._playback_token

    def _current_local_episode_key(self) -> str:
        if self.current_media_kind != MEDIA_KIND_SHOW:
            return ""
        if not self.episodes or self.current_index < 0 or self.current_index >= len(self.episodes):
            return ""
        try:
            return os.path.normcase(os.path.abspath(os.fspath(self.episodes[self.current_index])))
        except Exception:
            return str(self.episodes[self.current_index])

    @staticmethod
    def _episode_error_key(episode: Path) -> str:
        try:
            return os.path.normcase(os.path.abspath(os.fspath(episode)))
        except Exception:
            return str(episode)

    def _prune_local_error_memory(self) -> None:
        now = time.monotonic()
        self._local_error_attempts = {
            key: value
            for key, value in self._local_error_attempts.items()
            if now - float(value[1]) < LOCAL_PLAYBACK_ERROR_MEMORY_SECONDS
        }
        self._local_failed_until = {
            key: until
            for key, until in self._local_failed_until.items()
            if float(until) > now
        }

    def _schedule_local_error_stable_reset(self) -> None:
        """Forget a transient error after the retried episode plays stably."""
        if self.current_media_kind != MEDIA_KIND_SHOW:
            return

        episode_key = self._current_local_episode_key()
        if not episode_key:
            return

        token = self._playback_token
        self._cancel_local_error_stable_reset()

        async def _reset_after_stable_playback() -> None:
            await asyncio.sleep(LOCAL_PLAYBACK_ERROR_STABLE_RESET_SECONDS)
            if token != self._playback_token:
                return
            if episode_key != self._current_local_episode_key():
                return
            if not self._started_playback:
                return
            try:
                if self.get_time_ms() < 5_000:
                    return
            except Exception:
                return

            self._local_error_attempts.pop(episode_key, None)
            self._local_failed_until.pop(episode_key, None)
            log.info(
                "[VLC Recovery] Episode remained stable for %.0fs; cleared its error memory: %s",
                LOCAL_PLAYBACK_ERROR_STABLE_RESET_SECONDS,
                self.get_current_ep_name() or episode_key,
            )

        coro = _reset_after_stable_playback()
        if self._loop and self._loop.is_running():
            self._local_error_stable_task = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return

        try:
            loop = asyncio.get_running_loop()
            self._local_error_stable_task = loop.create_task(coro)
        except RuntimeError:
            coro.close()

    def _episode_recently_failed(self, episode: Path) -> bool:
        self._prune_local_error_memory()
        return self._local_failed_until.get(self._episode_error_key(episode), 0.0) > time.monotonic()

    def _pick_recovery_episode_index(
        self,
        episodes: List[Path],
        failed_path: Path,
        failed_index: int,
        *,
        random_pick: bool,
    ) -> Optional[int]:
        if not episodes:
            return None

        failed_key = self._episode_error_key(failed_path)
        candidates = [
            idx
            for idx, episode in enumerate(episodes)
            if self._episode_error_key(episode) != failed_key
            and not self._episode_recently_failed(episode)
        ]

        # If every alternative has a recent failure, allow one of those instead
        # of returning to the file that just failed.
        if not candidates:
            candidates = [
                idx
                for idx, episode in enumerate(episodes)
                if self._episode_error_key(episode) != failed_key
            ]

        if not candidates:
            return None

        if random_pick:
            return random.choice(candidates)

        # Normal mode keeps sequence order. If the failed path disappeared from
        # the refreshed cache, the item now at the old index is the next episode.
        try:
            current_in_fresh = episodes.index(failed_path)
            desired_start = current_in_fresh + 1
        except ValueError:
            desired_start = max(0, min(int(failed_index), len(episodes) - 1))

        for offset in range(len(episodes)):
            idx = (desired_start + offset) % len(episodes)
            if idx in candidates:
                return idx
        return candidates[0]

    async def _recover_from_local_playback_error(
        self,
        *,
        failed_show: str,
        failed_path: Path,
        failed_index: int,
        failed_token: int,
    ) -> None:
        if failed_token != self._playback_token:
            return
        if self._current_local_episode_key() != self._episode_error_key(failed_path):
            return

        shows = get_shows()

        if self.shuffle_mode == SHUFFLE_SHOWS:
            show_names = [name for name, episodes in shows.items() if episodes]
            if len(show_names) > 1:
                show_names = [name for name in show_names if name != failed_show]
            random.shuffle(show_names)

            for show_name in show_names:
                episodes = list(shows.get(show_name, []))
                candidates = [
                    idx for idx, episode in enumerate(episodes)
                    if not self._episode_recently_failed(episode)
                ]
                if not candidates:
                    candidates = list(range(len(episodes)))
                if not candidates:
                    continue

                next_index = random.choice(candidates)
                async with player_lock:
                    self.load_show(show_name, episodes, start_index=next_index)
                log.info(
                    "[VLC Recovery] Random mode moved from failed %s ep %d to %s ep %d",
                    failed_show,
                    failed_index + 1,
                    show_name,
                    next_index + 1,
                )
                log_history(show_name, episodes[next_index].stem, next_index, "auto:error", user="Auto")
                channel = await _get_tv_channel_safe()
                await _repost_panel_safe(channel)
                return

        episodes = list(shows.get(failed_show, []))
        next_index = self._pick_recovery_episode_index(
            episodes,
            failed_path,
            failed_index,
            random_pick=self.shuffle_mode == SHUFFLE_EPISODES,
        )

        if next_index is None:
            self.last_error = (
                f"VLC could not play {failed_path.stem}. "
                "No different episode is currently available, so playback was stopped."
            )
            log.warning("[VLC Recovery] No alternate episode available after failure: %s", failed_path)
            await _update_panel_safe()
            return

        async with player_lock:
            self.load_show(failed_show, episodes, start_index=next_index)

        mode_label = "random episode" if self.shuffle_mode == SHUFFLE_EPISODES else "next episode"
        log.info(
            "[VLC Recovery] Skipped failed %s ep %d and loaded %s ep %d",
            failed_show,
            failed_index + 1,
            mode_label,
            next_index + 1,
        )
        log_history(failed_show, episodes[next_index].stem, next_index, "auto:error", user="Auto")
        channel = await _get_tv_channel_safe()
        await _repost_panel_safe(channel)

    async def _panel_progress_loop(self, token: int) -> None:
        while token == self._panel_progress_token:
            await asyncio.sleep(PANEL_PROGRESS_UPDATE_INTERVAL)

            if token != self._panel_progress_token:
                return
            if not self.current_show:
                return

            try:
                playback_token = self._playback_token
                seek_generation = self._backward_seek_generation
                if (
                    self._stremio_completion_token != playback_token
                    and self._stream_handoff_token != playback_token
                    and (self.gf2_replay is not None or self.submitted_stremio_state() is not None)
                    and self.player is not None
                    and self.player.get_state() == vlc.State.Ended
                ):
                    self._dispatch(
                        self._handle_end_reached(playback_token, seek_generation, signal="Ended poll"),
                        "Video completion poll",
                    )
                await _update_panel_safe()
            except Exception as e:
                log.debug("Panel progress update failed: %s", e)

    def _cancel_panel_progress_updates(self) -> None:
        self._panel_progress_token += 1
        task = self._panel_progress_task
        self._panel_progress_task = None
        if task is not None:
            try:
                if hasattr(task, "done") and not task.done():
                    task.cancel()
            except Exception:
                pass

    def _restart_panel_progress_updates(self) -> None:
        self._cancel_panel_progress_updates()
        self._panel_progress_token += 1
        token = self._panel_progress_token
        coro = self._panel_progress_loop(token)

        if self._loop and self._loop.is_running():
            self._panel_progress_task = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return

        try:
            loop = asyncio.get_running_loop()
            self._panel_progress_task = loop.create_task(coro)
        except RuntimeError:
            log.debug("Could not schedule panel progress updater: no running event loop")

    def _cancel_introdb_skip_monitor(self) -> None:
        self._introdb_skip_token += 1
        task = self._introdb_skip_task
        self._introdb_skip_task = None
        self._introdb_current_key = ""
        self._introdb_skipped_segment_keys.clear()
        if task is not None:
            try:
                if hasattr(task, "done") and not task.done():
                    task.cancel()
                elif hasattr(task, "cancel"):
                    task.cancel()
            except Exception:
                pass

    def _introdb_segment_enabled(self, segment_type: str) -> bool:
        value = str(segment_type or "").strip().lower()
        if value == "intro":
            return bool(INTRODB_SKIP_INTROS)
        if value == "recap":
            return bool(INTRODB_SKIP_RECAPS)
        if value == "credits":
            return bool(INTRODB_SKIP_OUTROS)
        if value == "preview":
            return bool(INTRODB_SKIP_PREVIEWS)
        return False

    def _restart_introdb_skip_monitor(self) -> None:
        self._cancel_introdb_skip_monitor()

        if not INTRODB_SKIP_ENABLED:
            return
        if introdb_tools is None:
            return
        if self.current_media_kind != MEDIA_KIND_SHOW:
            return
        if not self.current_show or not self.episodes:
            return
        if self.current_index < 0 or self.current_index >= len(self.episodes):
            return

        episode_path = self.episodes[self.current_index]
        show_name = str(self.current_show or "")
        episodes_snapshot = list(self.episodes)
        episode_index = int(self.current_index)

        self._introdb_skip_token += 1
        token = self._introdb_skip_token
        coro = self._introdb_skip_loop(token, show_name, episode_path, episodes_snapshot, episode_index)

        if self._loop and self._loop.is_running():
            self._introdb_skip_task = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return

        try:
            loop = asyncio.get_running_loop()
            self._introdb_skip_task = loop.create_task(coro)
        except RuntimeError:
            log.debug("Could not schedule TheIntroDB auto-skip monitor: no running event loop")

    def _introdb_same_episode(self, token: int, show_name: str, episode_path: Path, episode_index: int) -> bool:
        if token != self._introdb_skip_token:
            return False
        if self.current_media_kind != MEDIA_KIND_SHOW:
            return False
        if str(self.current_show or "") != show_name:
            return False
        if int(self.current_index) != int(episode_index):
            return False
        if not self.episodes or episode_index < 0 or episode_index >= len(self.episodes):
            return False
        try:
            return Path(self.episodes[episode_index]).resolve(strict=False) == Path(episode_path).resolve(strict=False)
        except Exception:
            return str(self.episodes[episode_index]) == str(episode_path)

    async def _introdb_skip_loop(
        self,
        token: int,
        show_name: str,
        episode_path: Path,
        episodes_snapshot: List[Path],
        episode_index: int,
    ) -> None:
        # Let VLC report duration first; TheIntroDB can use it for better matching.
        duration_ms = 0
        for _ in range(8):
            if not self._introdb_same_episode(token, show_name, episode_path, episode_index):
                return
            try:
                duration_ms = max(0, int(self.get_length_ms()))
            except Exception:
                duration_ms = 0
            if duration_ms > 0:
                break
            await asyncio.sleep(0.5)

        lookup = {}
        if introdb_tools is not None:
            try:
                lookup = await asyncio.to_thread(
                    introdb_tools.get_segments_for_episode,
                    show_name,
                    episode_path,
                    episodes_snapshot,
                    episode_index,
                    duration_ms,
                )
            except Exception as e:
                log.debug("TheIntroDB lookup failed for %s: %s", episode_path.name, e)

        if not self._introdb_same_episode(token, show_name, episode_path, episode_index):
            return

        segments = lookup.get("segments") if isinstance(lookup, dict) else []
        local_roots = [x["path"] for x in TV_LIBRARY_ROOTS if isinstance(x, dict) and x.get("path")]
        def actual_mrl():
            with self._vlc_lock:
                media = self.player.get_media() if self.player is not None else None
                return media.get_mrl() if media is not None else ""
        if duration_ms > 0 and not getattr(self, "current_online_episode", None):
            try:
                local_markers = await asyncio.to_thread(
                    intro_local_policy.automatic_markers, episode_path, local_roots, actual_mrl(),
                    show_name, duration_ms, lookup, self._introdb_segment_enabled,
                )
            except Exception:
                log.debug("IntroFinder evidence unavailable for current episode", exc_info=True)
                local_markers = []
            if not self._introdb_same_episode(token, show_name, episode_path, episode_index):
                return
            segments = (segments if isinstance(segments, list) else []) + local_markers

        if not isinstance(segments, list) or not segments:
            reason = str(lookup.get("reason") or "no_segments") if isinstance(lookup, dict) else "no_segments"
            log.debug("TheIntroDB: no skip segments for %s (%s)", episode_path.name, reason)
            return

        enabled_segments = [
            segment for segment in segments
            if isinstance(segment, dict) and self._introdb_segment_enabled(str(segment.get("type") or ""))
        ]
        if not enabled_segments:
            return

        episode_data = lookup.get("episode") if isinstance(lookup, dict) else {}
        if isinstance(episode_data, dict):
            log.info(
                "TheIntroDB ready for %s S%sE%s: %d segment(s)",
                show_name,
                episode_data.get("season", "?"),
                episode_data.get("episode", "?"),
                len(enabled_segments),
            )
        else:
            log.info("TheIntroDB ready for %s: %d segment(s)", show_name, len(enabled_segments))

        while self._introdb_same_episode(token, show_name, episode_path, episode_index):
            await asyncio.sleep(INTRODB_POLL_INTERVAL)

            if not self._introdb_same_episode(token, show_name, episode_path, episode_index):
                return
            if self.is_paused():
                continue

            try:
                current_ms = int(self.get_time_ms())
                length_ms = int(self.get_length_ms())
            except Exception:
                continue

            if current_ms < 0:
                continue

            for segment in enabled_segments:
                seg_type = str(segment.get("type") or "").strip().lower()
                start_ms = int(segment.get("start_ms") or 0)
                raw_end = segment.get("end_ms")
                end_ms = int(raw_end) if raw_end is not None else None
                segment_key = str(segment.get("key") or f"{seg_type}:{start_ms}:{end_ms}")

                if segment_key in self._introdb_skipped_segment_keys:
                    continue
                if current_ms < start_ms:
                    continue
                if end_ms is not None and current_ms >= max(start_ms, end_ms - 250):
                    continue

                if segment.get("source") == "local_audio_fallback":
                    target_ms = intro_local_policy.seek_target(
                        segment, current_ms, length_ms, duration_ms, self.nav_guard_active()
                    )
                    if target_ms is None:
                        continue
                    mrl = actual_mrl()
                    if not await asyncio.to_thread(intro_local_policy.still_eligible, episode_path, local_roots, mrl, segment):
                        continue
                    async with player_lock:
                        if (
                            not self._introdb_same_episode(token, show_name, episode_path, episode_index)
                            or self.is_paused()
                            or getattr(self, "current_online_episode", None)
                            or not self._introdb_segment_enabled(seg_type)
                            or actual_mrl() != mrl
                        ):
                            return
                        with self._vlc_lock:
                            if self.player is None:
                                return
                            target_ms = intro_local_policy.seek_target(
                                segment, int(self.get_time_ms()), int(self.get_length_ms()),
                                duration_ms, self.nav_guard_active(),
                            )
                            if target_ms is None:
                                continue
                            self._introdb_skipped_segment_keys.add(segment_key)
                            self.player.set_time(target_ms)
                    log.info("IntroFinder auto-skipped %s for %s to %s",
                             seg_type, episode_path.name, format_ms(target_ms))
                    save_state(self)
                    await _update_panel_safe()
                    break

                if seg_type in {"intro", "recap"}:
                    if end_ms is None:
                        continue
                    if end_ms - start_ms < INTRODB_MIN_SEGMENT_MS:
                        continue
                    target_ms = end_ms + INTRODB_SEEK_PAST_MS
                    if length_ms > 0:
                        target_ms = min(target_ms, max(0, length_ms - 1000))
                    if target_ms <= current_ms:
                        continue

                    self._introdb_skipped_segment_keys.add(segment_key)
                    with self._vlc_lock:
                        if self.player is not None:
                            self.player.set_time(target_ms)
                    log.info(
                        "TheIntroDB auto-skipped %s for %s: %s -> %s",
                        seg_type,
                        episode_path.name,
                        format_ms(current_ms),
                        format_ms(target_ms),
                    )
                    save_state(self)
                    await _update_panel_safe()
                    break

                if seg_type in {"credits", "preview"}:
                    if length_ms > 0 and start_ms >= length_ms - 1500:
                        continue
                    if end_ms is not None and end_ms - start_ms < INTRODB_MIN_SEGMENT_MS:
                        continue

                    self._introdb_skipped_segment_keys.add(segment_key)
                    log.info(
                        "TheIntroDB auto-skipped %s/outro for %s at %s",
                        seg_type,
                        episode_path.name,
                        format_ms(current_ms),
                    )
                    async with player_lock:
                        if self._introdb_same_episode(token, show_name, episode_path, episode_index):
                            self.next_episode()
                    return

    def _reset_to_idle_state(self) -> None:
        self._cancel_audio_selection()
        self.current_online_episode = None
        self.resume_online_episode = None
        self.online_continuation_paused = False
        self.gf2_replay = None
        self.current_media_kind = MEDIA_KIND_SHOW
        self.current_show = None
        self.current_stream_category = None
        self.current_stream_name = None
        self.current_stream_title = None
        self.current_stream_uploader = None
        self.current_stream_url = None
        self.current_stream_original_url = None
        self.current_stream_source_type = STREAM_SOURCE_DIRECT
        self.episodes = []
        self.current_index = 0
        self._vlc_advanced = False
        self._started_playback = False
        self._stream_started_at = 0.0
        self._ignore_stream_end_until = 0.0
        self._cancel_stream_start_watchdog()
        self._cancel_panel_progress_updates()
        self._cancel_introdb_skip_monitor()
        self._cancel_local_error_stable_reset()
        self._spotify_duration_ms = 0
        self._spotify_started_at = 0.0
        self._pending_spotify_audio_start_url = ""
        self._pending_spotify_audio_started_at = 0.0
        self._force_fresh_spotify_audio_on_next_start = False

    async def stop_everything(self, *, clear_queue_items: bool = True) -> bool:
        """Hard stop: stop playback, close Spotify/karaoke, clear queue, and go idle."""
        self.gf3_session = None
        self._cancel_rumble_request()
        if clear_queue_items:
            clear_queue(cancel_prefetch=True)
        else:
            cancel_queue_prefetch_tasks()

        self._cancel_spotify_end_task()
        self._cancel_stream_start_watchdog()
        self._cancel_panel_progress_updates()
        self._stop_youtube_remux_bridge(keep_gf2_download=True)
        self._stop_spotify_browser()
        spotify_tools.close_current_karaoke()

        try:
            async with player_lock:
                self._save_current_show_bookmark()
                self._playback_token += 1
                self._cancel_pending_ui_tasks()
                try:
                    if self.list_player is not None:
                        self.list_player.stop()
                except Exception:
                    pass

                try:
                    if self.player is not None:
                        self.player.stop()
                except Exception:
                    pass

                self._discard_gf2_download()
                self._ensure_vlc(stream_mode=False)
                self._clear_resume_state()
                self._reset_to_idle_state()
                self.last_error = None
                save_state(self)
        except Exception as e:
            self.last_error = str(e)
            log.warning("Hard stop failed: %s", e)
            return False

        await _update_panel_safe()
        return True

    async def _resume_previous_local_video(self) -> bool:
        if self.resume_online_episode:
            saved = self.resume_online_episode
            self.resume_online_episode = None
            try:
                return await self.play_online_episode(saved["context"], position_ms=saved.get("position_ms", 0), trigger="restore")
            except Exception as exc:
                log.warning("Could not resume online show: %s", exc)
                return False
        show_name = self.resume_show_name
        if not show_name or self._restoring_interrupted_show:
            return False

        episodes = get_shows().get(show_name, [])
        episode_index = max(0, min(self.resume_episode_index, len(episodes) - 1))
        saved_path = self.resume_episode_path
        if saved_path:
            episode_index = next((idx for idx, episode in enumerate(episodes)
                                  if self._episode_error_key(episode) == saved_path), -1)
        if not episodes or episode_index < 0:
            self.last_error = f"The interrupted episode of {show_name} is unavailable."
            log.warning("[Resume] %s", self.last_error)
            return False

        position_ms = self.resume_position_ms
        expected_token = self._playback_token
        async with player_lock:
            if expected_token != self._playback_token or self._restoring_interrupted_show:
                return False
            self._restoring_interrupted_show = True
            self.shuffle_mode = self.resume_shuffle_mode
            try:
                loaded = await asyncio.to_thread(self.load_show, show_name, episodes, start_index=episode_index)
            except Exception as exc:
                self.last_error = str(exc)
                loaded = False
            resume_token = self._playback_token
            task = self.restore_position(position_ms, bookmark=True, confirm=True) if loaded else None

        try:
            restored = bool(task and await task)
        except asyncio.CancelledError:
            if resume_token != self._playback_token:
                return False
            raise
        except Exception as exc:
            self.last_error = str(exc)
            restored = False
        finally:
            self._restoring_interrupted_show = False

        async with player_lock:
            if resume_token != self._playback_token:
                return False
            if not restored:
                error = self.last_error or f"Could not restore {show_name} at {format_ms(position_ms)}."
                self._playback_token += 1
                await asyncio.to_thread(self._stop_vlc_media)
                self._reset_to_idle_state()
                self.last_error = error
                save_state(self)
                log.warning("[Resume] %s", error)
                return False

            self._clear_resume_state()
            save_state(self)
        log_history(show_name, episodes[episode_index].stem, episode_index, "restore", user="Auto")
        log.info("[Resume] Returned to %s episode %d at %s", show_name, episode_index + 1, format_ms(position_ms))
        return True

    def _build_instance(self, stream_mode: bool = False, normalize: bool = False) -> vlc.Instance:
        options = [
            "--quiet",
            "--verbose=-1",
            "--file-caching=3000",
            "--network-caching=5000",
            "--disc-caching=3000",
            "--live-caching=5000",
            "--no-sub-autodetect-file",
            "--avcodec-hw=none",
            "--no-video-title-show",
            "--no-snapshot-preview",
        ]

        # Linux Mint/mini-PC fix:
        # VLC can still probe EGL/VA-API/DRI3 video paths even with hardware
        # decoding disabled, which creates noisy libEGL/libva warnings and can
        # cause black/unstable output on machines without working GPU drivers.
        # Force a plain X11 software video output on Linux by default. Windows
        # keeps the exact old behavior. Set VLC_LINUX_VOUT=auto to let VLC choose.
        if getattr(platform_runtime, "IS_LINUX", False):
            options.append(f"--video-title=Goonflix VLC {os.getpid()}")
            linux_vout = os.getenv("VLC_LINUX_VOUT", "xcb_x11").strip()
            if linux_vout and linux_vout.lower() not in {"auto", "default"}:
                options.append(f"--vout={linux_vout}")
            if os.getenv("VLC_LINUX_DISABLE_DIRECT_RENDERING", "1").strip().lower() not in {"0", "false", "no", "off"}:
                options.append("--no-avcodec-dr")

        extra_vlc_options = os.getenv("TV_BOT_EXTRA_VLC_OPTIONS", "").strip()
        if extra_vlc_options:
            try:
                import shlex
                options.extend(shlex.split(extra_vlc_options))
            except Exception as e:
                log.warning("Could not parse TV_BOT_EXTRA_VLC_OPTIONS: %s", e)

        if stream_mode:
            # Keep the newer stream feature, but use the old/stable VLC timing behavior.
            # Do NOT force clock-jitter/clock-synchro/drop-late/skip-frames here; those
            # can make VLC/PipeWire/Discord capture renegotiate or resync audio, which
            # sounds like volume ducking even when VLC's volume slider stays unchanged.
            options.extend([
                "--network-caching=8000",
                "--live-caching=8000",
            ])

        if normalize:
            options.extend([
                "--audio-filter=goonflix_loudness",
                f"--goonflix-gain-file={self._stream_gain.path}",
                "--no-spdif",
            ])
        return vlc.Instance(*options)

    def _wire_vlc_events(self) -> None:
        if self.list_player is not None:
            lp_em = self.list_player.event_manager()
            lp_em.event_attach(
                vlc.EventType.MediaListPlayerNextItemSet,
                self._on_vlc_next_item,
            )

        if self.player is not None:
            p_em = self.player.event_manager()
            p_em.event_attach(vlc.EventType.MediaPlayerEncounteredError, self._on_vlc_error)
            p_em.event_attach(vlc.EventType.MediaPlayerEndReached, self._on_vlc_end_reached)
            p_em.event_attach(vlc.EventType.MediaPlayerLengthChanged, self._on_vlc_length_changed)
            p_em.event_attach(vlc.EventType.MediaPlayerTimeChanged, self._on_vlc_time_changed)
            p_em.event_attach(vlc.EventType.MediaPlayerPaused, self._on_vlc_paused)
            p_em.event_attach(vlc.EventType.MediaPlayerPlaying, self._on_vlc_playing)
            p_em.event_attach(vlc.EventType.MediaPlayerMediaChanged, self._on_vlc_media_changed)
            for name in ("MediaPlayerESAdded", "MediaPlayerESSelected"):
                event_type = getattr(vlc.EventType, name, None)
                if event_type is not None:
                    p_em.event_attach(event_type, self._on_vlc_subtitle_event)

    def _recreate_player(self, stream_mode: bool = False) -> None:
        """Ensure VLC exists without creating a fresh audio session every time.

        Older stable builds kept one VLC instance/player alive. The newer bot
        rebuilt VLC when switching between local videos and streams, which can
        make PipeWire/PulseAudio/Discord capture treat playback as a brand-new
        app stream. That sounds like a low-volume fade-in/ramp even when VLC's
        own volume slider never moves.

        So this function now only creates VLC when it is missing. For normal
        media changes it stops the current item and reuses the same instance,
        media player, and audio session. Set TV_VLC_FORCE_RECREATE=1 only for
        troubleshooting if you intentionally want the old rebuild behavior.
        """
        with self._vlc_lock:
            normalize = stream_mode and self._stream_gain.available
            force_recreate = os.getenv("TV_VLC_FORCE_RECREATE", "0").strip().lower() in {"1", "true", "yes", "on"}

            if (
                not force_recreate
                and self._audio_filter_active == normalize
                and self.instance is not None
                and self.player is not None
                and self.list_player is not None
            ):
                try:
                    self.list_player.stop()
                except Exception:
                    pass
                try:
                    self.player.stop()
                except Exception:
                    pass

                self._youtube_retired_streams.clear()

                # When switching from a local media list to a direct/YouTube
                # stream, clear the old list but keep the same media player.
                if stream_mode:
                    try:
                        self.list_player.set_media_list(self.instance.media_list_new())
                    except Exception:
                        pass

                # One normal set is fine. Do not repeatedly force volume during
                # playback; the slider was not the source of the ramp/dip.
                try:
                    self.player.audio_set_volume(self._vlc_volume())
                except Exception:
                    pass
                return

            old_list_player = self.list_player
            old_player = self.player
            old_instance = self.instance

            self.player = None
            self.list_player = None
            self.instance = None

            try:
                if old_list_player is not None:
                    old_list_player.stop()
            except Exception:
                pass

            try:
                if old_player is not None:
                    old_player.stop()
            except Exception:
                pass

            for obj in (old_list_player, old_player, old_instance):
                try:
                    release = getattr(obj, "release", None)
                    if callable(release):
                        release()
                except Exception:
                    pass

            self._youtube_retired_streams.clear()
            self._audio_filter_active = False
            self.instance = self._build_instance(stream_mode=stream_mode, normalize=normalize)
            if normalize and self.instance is None:
                self._stream_gain.close()
                normalize = False
                self.instance = self._build_instance(stream_mode=stream_mode)
            self._audio_filter_active = normalize
            if stream_mode and not normalize and not self._reported_filter_unavailable:
                self._reported_filter_unavailable = True
                log.warning("Video-stream loudness normalization is unavailable on this host")
            self.player = self.instance.media_player_new()
            self.list_player = self.instance.media_list_player_new()
            self.list_player.set_media_player(self.player)
            self._wire_vlc_events()

            try:
                self.player.audio_set_volume(self._vlc_volume())
            except Exception:
                pass

    def _release_vlc(self) -> None:
        self._cancel_audio_selection()
        self._stop_spotify_browser()

        with self._vlc_lock:
            old_list_player = self.list_player
            old_player = self.player
            old_instance = self.instance

            self.player = None
            self.list_player = None
            self.instance = None

            try:
                if old_list_player is not None:
                    old_list_player.stop()
            except Exception:
                pass

            try:
                if old_player is not None:
                    old_player.stop()
            except Exception:
                pass

            for obj in (old_list_player, old_player, old_instance):
                try:
                    release = getattr(obj, "release", None)
                    if callable(release):
                        release()
                except Exception:
                    pass

            self._youtube_retired_streams.clear()
            self._vlc_advanced = False
            self._started_playback = False
            self._cancel_local_error_stable_reset()
            log.debug("VLC instance released")

    def _ensure_vlc(self, stream_mode: bool = False) -> None:
        if (self.instance is not None and self.player is not None and self.list_player is not None
                and self._audio_filter_active == (stream_mode and self._stream_gain.available)):
            return
        self._recreate_player(stream_mode=stream_mode)

    def _dispatch(self, coro, label: str = "TVPlayer callback") -> None:
        """Schedule a coroutine from either VLC worker threads or the Discord loop."""
        if coro is None:
            return

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        try:
            if self._loop and self._loop.is_running():
                if running_loop is self._loop:
                    task = self._loop.create_task(coro)
                    task.add_done_callback(lambda done: _log_background_result(done, label))
                else:
                    future = asyncio.run_coroutine_threadsafe(coro, self._loop)
                    future.add_done_callback(lambda done: _log_background_result(done, label))
                return

            if running_loop is not None:
                task = running_loop.create_task(coro)
                task.add_done_callback(lambda done: _log_background_result(done, label))
                return
        except Exception as e:
            log.warning("Could not schedule %s: %s", label, e)

        if inspect.iscoroutine(coro):
            coro.close()
        log.debug("Dropped %s because no running event loop was available", label)

    def _apply_target_volume(self, reason: str = "", force: bool = False) -> bool:
        """Re-apply the bot-controlled VLC volume if libVLC drifts from it."""
        if self.current_media_kind == MEDIA_KIND_STREAM and self.current_stream_source_type == STREAM_SOURCE_SPOTIFY:
            return False

        with self._vlc_lock:
            if self.player is None:
                return False

            target = self._vlc_volume()
            try:
                current = self.player.audio_get_volume()
            except Exception:
                current = -1

            if not force and current == target:
                return False

            try:
                if self.player.audio_set_volume(target) == -1:
                    self.player.audio_set_volume(min(100, target))
                    log.warning("VLC rejected the requested video volume of %d%%", target)
                    return False
                if current >= 0 and current != target:
                    log.info(
                        "VLC volume drift corrected%s: %s%% -> %s%%",
                        f" during {reason}" if reason else "",
                        current,
                        target,
                    )
                return True
            except Exception as e:
                log.debug("Could not re-apply VLC volume%s: %s", f" during {reason}" if reason else "", e)
                return False

    def _volume_guard_tick(self, reason: str = "time update") -> None:
        now = time.monotonic()
        if now - self._last_volume_reapply_time < VOLUME_REAPPLY_INTERVAL:
            return
        self._last_volume_reapply_time = now
        self._apply_target_volume(reason)

    def _on_vlc_next_item(self, event) -> None:
        self._vlc_advanced = True
        self._dispatch(self._handle_auto_advance())

    def _bind_terminal_events(self) -> None:
        if self.player is None:
            return
        token = self._playback_token
        manager = self.player.event_manager()
        manager.event_detach(vlc.EventType.MediaPlayerEndReached)
        manager.event_detach(vlc.EventType.MediaPlayerEncounteredError)
        manager.event_attach(vlc.EventType.MediaPlayerEndReached,
                             lambda event: self._on_vlc_end_reached(event, token))
        manager.event_attach(vlc.EventType.MediaPlayerEncounteredError,
                             lambda event: self._on_vlc_error(event, token))

    def _on_vlc_end_reached(self, event, playback_token=None) -> None:
        token = self._playback_token if playback_token is None else playback_token
        if token != self._playback_token or token == self._rumble_startup_token or self._backward_seek_pending:
            return
        self._dispatch(self._handle_end_reached(token, self._backward_seek_generation))

    def _on_vlc_error(self, event, playback_token=None) -> None:
        token = self._playback_token if playback_token is None else playback_token
        if token != self._rumble_startup_token:
            self._dispatch(self._handle_error(token))

    def _on_vlc_length_changed(self, event) -> None:
        self._dispatch(_update_panel_safe())

    def _on_vlc_time_changed(self, event) -> None:
        # Old stable behavior: do not repeatedly re-apply VLC volume during playback.
        # The VLC slider was not moving when the dip happened, so repeatedly forcing
        # audio_set_volume() can make the output path worse without fixing the cause.
        now = time.monotonic()
        if now - self._last_panel_progress_update_time >= PANEL_PROGRESS_UPDATE_INTERVAL:
            self._last_panel_progress_update_time = now
            self._dispatch(_update_panel_safe())
        if now - self._last_pos_save_time >= POSITION_SAVE_INTERVAL:
            self._dispatch(self._handle_time_changed())

    def _on_vlc_paused(self, event) -> None:
        self._dispatch(_update_panel_safe())

    def _on_vlc_subtitle_event(self, event) -> None:
        self.schedule_subtitles()

    def schedule_subtitles(self) -> None:
        self._dispatch(self._refresh_subtitles(), "subtitle selection")

    def _youtube_feature_key(self):
        if (not self._started_playback or self.current_media_kind != MEDIA_KIND_STREAM
                or self.current_stream_source_type != STREAM_SOURCE_YOUTUBE):
            return None
        video = youtube_id(self.current_stream_original_url)
        return (self._playback_token, video) if video else None

    def youtube_feature_status(self) -> list[str]:
        key = self._youtube_feature_key()
        if key is None:
            return []
        statuses = []
        for name, enabled in (("Subtitles", settings.subtitles), ("Comments", settings.comments)):
            if not enabled:
                continue
            record = self._youtube_status.get(name)
            if record and record[0] == key[0]:
                statuses.append(f"{name}  {record[1]}")
            elif name == "Comments" and source_for(self.current_stream_original_url, self._overlay_metadata, settings) is None:
                statuses.append("Comments  Unavailable for this video")
        return statuses

    async def set_youtube_feature_status(self, name, token, message):
        key = self._youtube_feature_key()
        if key is None or key[0] != token or self._youtube_status.get(name) == (token, message):
            return
        self._youtube_status[name] = (token, message)
        self._dispatch(_update_panel_safe(), "YouTube feature status")

    def _clear_youtube_caption(self):
        task, self._caption_task = self._caption_task, None
        if task is not None and not task.done():
            task.cancel()
        self._caption_key = None
        self._caption_file = None
        if self._caption_directory is not None:
            self._caption_directory.cleanup()
            self._caption_directory = None
        return task

    async def _sync_youtube_caption_job(self) -> None:
        key = self._youtube_feature_key()
        if self._caption_key is not None and self._caption_key != key:
            self._clear_youtube_caption()
        if not settings.subtitles:
            if self._caption_task is not None and not self._caption_task.done():
                self._clear_youtube_caption()
            return
        if key is not None and self._caption_key != key:
            self._caption_key = key
            task = self._caption_task = asyncio.create_task(self._fetch_youtube_caption(key))
            task.add_done_callback(lambda done: _log_background_result(done, "YouTube captions"))

    async def _fetch_youtube_caption(self, key) -> None:
        token, video = key
        await self.set_youtube_feature_status("Subtitles", token, "Loading")
        try:
            content = await youtube_features.captions(video)
            if key != self._youtube_feature_key() or not settings.subtitles:
                return
            if content is None:
                await self.set_youtube_feature_status("Subtitles", token, "No English captions available")
                return
            self._caption_directory = tempfile.TemporaryDirectory(prefix="goonflix-vlc-caption-", ignore_cleanup_errors=True)
            path = Path(self._caption_directory.name) / "English.vtt"
            path.write_bytes(content)
            self._caption_file = path
            await self._refresh_subtitles()
        except (OSError, RuntimeError, ValueError, asyncio.TimeoutError):
            await self.set_youtube_feature_status("Subtitles", token, "Could not load")

    async def _refresh_subtitles(self) -> None:
        await self._sync_youtube_caption_job()
        self._subtitles_dirty = True
        if self._subtitles_pending:
            return
        self._subtitles_pending = True
        try:
            # ES-added may precede the selectable track list. Coalesce a burst
            # of events without dropping a Settings change during the read.
            while self._subtitles_dirty:
                await asyncio.sleep(0.08)
                self._subtitles_dirty = False
                result = await asyncio.to_thread(self._apply_subtitles)
                if result is not None:
                    token, accepted = result
                    await self.set_youtube_feature_status("Subtitles", token, "Ready" if accepted else "Could not attach")
        finally:
            self._subtitles_pending = False

    def _apply_subtitles(self) -> None:
        with self._vlc_lock:
            if self.player is not None:
                local_path = None
                if settings.subtitles and self.current_media_kind == MEDIA_KIND_SHOW and self.episodes:
                    index = self.get_actual_ep_index()
                    if 0 <= index < len(self.episodes):
                        local_path = self.episodes[index]
                token = self._playback_token
                path = self._caption_file if self._caption_key == self._youtube_feature_key() else None
                result = self._subtitles.apply(vlc, self.player, settings.subtitles, token, local_path, path)
                if result is not None:
                    return (token, result)
        return None

    async def _verify_mode_volume(self, token, player) -> None:
        await asyncio.sleep(0.15)
        await asyncio.to_thread(self._verify_mode_volume_for_player, token, player)

    def _verify_mode_volume_for_player(self, token, player) -> None:
        with self._vlc_lock:
            if token == self._playback_token and self.player is player and self._started_playback:
                self._apply_target_volume("playback startup")

    async def _verify_stream_loudness(self, token) -> None:
        for _ in range(12):
            await asyncio.sleep(0.2)
            if token != self._playback_token or not self._audio_filter_active:
                return
            if self._stream_gain.processing:
                await asyncio.to_thread(self._apply_target_volume)
                return
        if token == self._playback_token and self._audio_filter_active:
            self._normalization_failed_token = token
            log.warning("The VLC loudness filter did not report processing this video stream")
            await _update_panel_safe()

    def _on_vlc_playing(self, event) -> None:
        self._started_playback = True
        if self._volume_checked_token != self._playback_token:
            self._volume_checked_token = self._playback_token
            self._dispatch(self._verify_mode_volume(self._playback_token, self.player), "startup volume")
        if self._audio_filter_active and self._normalization_checked_token != self._playback_token:
            self._normalization_checked_token = self._playback_token
            self._dispatch(self._verify_stream_loudness(self._playback_token), "stream loudness verification")
        self._schedule_audio_selection()
        self.schedule_subtitles()
        self._cancel_stream_start_watchdog()
        if self.current_stream_source_type == STREAM_SOURCE_YOUTUBE:
            self._youtube_startup_retry_count = 0
            self._youtube_startup_retry_url = ""
        self._schedule_local_error_stable_reset()
        now = time.monotonic()
        if now - self._last_playing_evt_time >= 2.0:
            self._last_playing_evt_time = now
            self._dispatch(_update_panel_safe())

    def _on_vlc_media_changed(self, event) -> None:
        self._volume_checked_token = None
        self._cancel_audio_selection()
        self._schedule_audio_selection()
        self._dispatch(_update_panel_safe())

    async def _handle_auto_advance(self) -> None:
        if self.nav_guard_active():
            return

        actual_idx = self.get_actual_ep_index()
        if actual_idx < 0 or actual_idx == self.current_index:
            return

        old_idx = self.current_index
        self.current_index = actual_idx
        self._restart_introdb_skip_monitor()
        ep_name = self.get_current_ep_name() or ""
        shows = get_shows()

        if self.shuffle_mode == SHUFFLE_EPISODES:
            if self.current_show and self.current_show in shows:
                episodes = shows[self.current_show]
                ep_index = self.pick_random_episode_in_current_show()
                log.info(
                    "[VLC Event] Shuffle Episodes: %s ep %d -> ep %d",
                    self.current_show,
                    old_idx + 1,
                    ep_index + 1,
                )
                async with player_lock:
                    self.load_show(self.current_show, episodes, start_index=ep_index)
                log_history(self.current_show, episodes[ep_index].stem, ep_index, "auto:shuffle", user="Auto")
                channel = await _get_tv_channel_safe()
                await _repost_panel_safe(channel)
                return

        elif self.shuffle_mode == SHUFFLE_SHOWS:
            show_name = self.pick_shuffle_show()
            if show_name:
                episodes = shows[show_name]
                ep_index = random.randint(0, len(episodes) - 1)
                log.info(
                    "[VLC Event] Random Show: %s ep %d -> %s ep %d",
                    self.current_show,
                    old_idx + 1,
                    show_name,
                    ep_index + 1,
                )
                async with player_lock:
                    self.load_show(show_name, episodes, start_index=ep_index)
                log_history(show_name, episodes[ep_index].stem, ep_index, "auto:shuffle", user="Auto")
                channel = await _get_tv_channel_safe()
                await _repost_panel_safe(channel)
                return

        log.info(
            "[VLC Event] Auto-advanced: ep %d -> ep %d (%s)",
            old_idx + 1,
            actual_idx + 1,
            ep_name,
        )
        log_history(self.current_show, ep_name, actual_idx, "auto:ended", user="Auto")
        save_state(self)

        if play_queue and self.shuffle_mode == SHUFFLE_OFF:
            if await self._play_next_queue_item():
                channel = await _get_tv_channel_safe()
                await _repost_panel_safe(channel)
                return

        await _update_panel_safe()

    def _gf3_background(self, coro):
        task = asyncio.create_task(coro)
        self._gf3_tasks.add(task)
        task.add_done_callback(self._gf3_tasks.discard)

    def _save_gf3_progress(self, session, *, final=False):
        if session.stale or not session.ready or session.playback != self._playback_token or self.player is None:
            return
        position = self.player.get_time()
        if position < 0:
            return
        payload = session.progress(position)
        try:
            stremio_progress(session.token, session.sequence)
        except OSError:
            log.exception("Could not persist Stremio progress")
        duration = self.player.get_length()
        if duration > 0:
            payload["duration_ms"] = duration
        save_state(self)

        async def send():
            try:
                await gf3_show.request(session.token, "progress", progress=payload)
            except gf3_show.StaleProgress:
                session.stale = True
                if self.gf3_session is session:
                    save_state(self)
                return
            except gf3_show.ShowError as exc:
                if final or session is self.gf3_session:
                    self.gf3_notice = f"{session.title}: save failed ({exc}). Last confirmed: {session.confirmed}."
                    await _update_panel_safe()
                return
            if payload["sequence"] > session.confirmed_sequence:
                session.confirmed_sequence = payload["sequence"]
                session.confirmed = f'S{payload["season"]}E{payload["episode"]} at {format_ms(position)}'

        self._gf3_background(send())

    async def _monitor_gf3(self, session, token, player):
        def current():
            return self.gf3_session is session and session.playback == token == self._playback_token

        target = session.episode["position_ms"]
        if target:
            # Startup has its own recovery timer. Begin the seek deadline once
            # VLC actually starts reading the episode.
            while current() and not self._started_playback:
                await asyncio.sleep(0.25)
            seek_sent = False
            for _ in range(gf3_show.RESTORE_ATTEMPTS):
                if not current():
                    return
                if player.is_seekable() and player.get_state() == vlc.State.Playing:
                    if not seek_sent:
                        player.set_time(target)
                        seek_sent = True
                    elif abs(player.get_time() - target) < 1500:
                        break
                await asyncio.sleep(0.25)
            else:
                if current():
                    self.gf3_notice = f"{session.title}: VLC could not restore {format_ms(target)}. Saved bookmark retained."
                    await self.finish_gf3(session)
                return
        if not current():
            return
        session.ready = True
        while current():
            await asyncio.sleep(30)
            if current() and player.get_state() == vlc.State.Playing:
                self._save_gf3_progress(session)

    async def finish_gf3(self, session, *, save=False):
        await self._finish_stream(self._playback_token, gf3_session=session, save_gf3=save)

    async def advance_gf3_episode(self, session, expected_token):
        if (session is not self.gf3_session or expected_token is None
                or session.playback != expected_token or self._playback_token != expected_token):
            return
        # Claim this episode before awaiting the resolver. EndReached, a second
        # click, and a startup error must share the same in-flight transition.
        session.ready = False
        session.playback = None
        self._cancel_stream_start_watchdog()
        episode = session.episode
        await self._resolve_gf3(session, after=f'{episode["season"]}:{episode["episode"]}')

    async def _recover_gf3(self, session):
        if session.playback is None or session is not self.gf3_session:
            return
        self._save_gf3_progress(session, final=True)
        session.playback = None
        session.ready = False
        ep = session.episode
        session.failed_urls.add(ep["url"])
        await self._resolve_gf3(session, failed=f'{ep["season"]}:{ep["episode"]}')

    async def _resolve_gf3(self, session, after=None, failed=None):
        action = "next" if after else "current"
        try:
            if self.gf3_session is not session:
                return
            episode = await gf3_show.request(session.token, action, after=after, failed=failed)
            async with player_lock:
                if self.gf3_session is not session:
                    return
                if episode is not None:
                    name = f'{session.title} S{episode["season"]:02}E{episode["episode"]:02}'
                    if failed and session.episode and (episode["season"], episode["episode"]) == (
                        session.episode["season"], session.episode["episode"]
                    ):
                        if episode["url"] in session.failed_urls:
                            raise gf3_show.ShowError("Server returned a stream that already failed")
                    else:
                        session.failed_urls.clear()
                    session.episode = episode
                    session.ready = False
                    try:
                        token = await asyncio.to_thread(self.play_stream, USER_STREAMS_CATEGORY, name,
                                                       episode["url"], gf2_media.DIRECT)
                    except Exception:
                        token = None
                    if token is None:
                        failed = f'{episode["season"]}:{episode["episode"]}'
                        session.playback = None
                        session.failed_urls.add(episode["url"])
                        self._gf3_background(self._resolve_gf3(session, failed=failed))
                        return
                    session.playback = token
                    session.ready = episode["position_ms"] == 0
                    self._gf3_background(self._monitor_gf3(session, token, self.player))
            if episode is None:
                if action == "current":
                    self.gf3_notice = f"{session.title}: no episode available. Playlist retained."
                await self.finish_gf3(session)
            else:
                await _update_panel_safe()
        except Exception as exc:
            if self.gf3_session is session:
                detail = str(exc) if isinstance(exc, gf3_show.ShowError) else type(exc).__name__
                if detail in ("current returned HTTP 404", "current returned HTTP 410"):
                    try:
                        stremio_progress(session.token, session.sequence, expired=True)
                    except OSError:
                        log.exception("Could not record expired Stremio session")
                log.warning("[GF3] %s request failed: %s", action, detail)
                self.gf3_notice = f"{session.title}: {action} {after or failed or ''} failed ({detail})."
                await self.finish_gf3(session)

    async def _play_queue_item(self, item: Dict[str, Any]) -> bool:
        if "gf3_token" in item:
            if not GF3_ENABLED:
                self.gf3_notice = "Goonflix show playback is disabled."
                return False
            identity = gf3_show.identity(item.get("gf3_token"), item.get("stream_name"))
            if not identity:
                self.gf3_notice = "Invalid saved Goonflix show."
                return False
            session = gf3_show.Session(*identity, sequence=stremio_progress(identity[0], item.get("sequence", 0)), stale=item.get("stale", False))
            async with player_lock:
                self.begin_stream_loading(USER_STREAMS_CATEGORY, session.title, "", gf2_media.DIRECT)
                self.gf3_session = session
                self.current_stream_name = self.current_stream_title = session.title
                self.gf3_notice = ""
                save_state(self)
            self._dispatch(_update_panel_safe(), "GF playlist loading")
            await self._resolve_gf3(session)
            return True
        if item.get("online_episode"):
            return await self.play_online_episode(item["online_episode"], user=str(item.get("added_by") or "Auto"), trigger="auto:queue")
        kind = str(item.get("media_kind") or MEDIA_KIND_SHOW)
        user = str(item.get("added_by") or "Auto")

        if kind == MEDIA_KIND_STREAM:
            stream_name = str(item.get("stream_name") or "Queued Stream").strip() or "Queued Stream"
            stream_url = str(item.get("stream_original_url") or item.get("stream_url") or "").strip()
            stream_category = str(item.get("stream_category") or USER_STREAMS_CATEGORY).strip() or USER_STREAMS_CATEGORY
            source_type = str(item.get("stream_source_type") or "").strip().lower()

            if not stream_url:
                log.warning("[Queue] Skipping queued stream with no URL: %s", stream_name)
                return False

            replay = item.get("gf2_replay")
            if rumble_media.handles(stream_url):
                playback = await self.start_rumble(stream_category, stream_name, stream_url,
                                                   recover=False, gf2_replay=replay)
                self.log_rumble_start(stream_category, stream_name, stream_url, playback, "auto:queue", user)
                return True

            prefetched = _consume_prefetched_stream_data(item)
            spotify_prefetched = _consume_prefetched_spotify_data(item)
            youtube_metadata = _youtube_metadata_from_queue_item(item) if source_type == STREAM_SOURCE_YOUTUBE else {}
            queue_id = str(item.get("queue_id") or "").strip()

            if source_type in {STREAM_SOURCE_YOUTUBE, STREAM_SOURCE_SPOTIFY} and queue_id:
                task = _queue_prefetch_tasks.get(queue_id)
                if task is not None and not task.done():
                    try:
                        await task
                    except Exception:
                        pass
                if source_type == STREAM_SOURCE_YOUTUBE:
                    prefetched = _consume_prefetched_stream_data(item)
                elif source_type == STREAM_SOURCE_SPOTIFY:
                    spotify_prefetched = _consume_prefetched_spotify_data(item)

            log.info("[Queue] Loading stream: %s (%s)", stream_name, source_type or "auto")

            await self.start_stream(
                stream_category, stream_name, stream_url, source_type,
                prefetched, spotify_prefetched, youtube_metadata,
                gf2_replay=replay, recover=False,
            )

            schedule_playlist_buffer(item)

            played_name = self.current_stream_title or self.current_stream_name or stream_name
            played_category = self.current_stream_category or stream_category
            played_source_type = self.current_stream_source_type or source_type
            played_url = self.current_stream_original_url or stream_url

            log_history(
                f"Stream · {played_category}",
                played_name,
                0,
                "auto:queue",
                user=user,
                stream_url=played_url,
                stream_original_url=played_url,
                stream_source_type=played_source_type,
                stream_category=played_category,
                stream_title=self.current_stream_title or played_name,
                stream_uploader=self.current_stream_uploader or played_category,
            )
            return True

        q_show = item.get("show_name")
        q_ep = int(item.get("episode_index", 0))
        shows = get_shows()

        if q_show not in shows:
            log.warning("[Queue] '%s' not in library — skipping", q_show)
            return False

        episodes = shows[q_show]
        if not episodes:
            log.warning("[Queue] '%s' has no episodes — skipping", q_show)
            return False

        q_ep = max(0, min(q_ep, len(episodes) - 1))
        log.info("[Queue] Loading show from queue: %s ep %d", q_show, q_ep + 1)

        async with player_lock:
            if not await asyncio.to_thread(self.load_show, q_show, episodes, start_index=q_ep):
                return False

        log_history(q_show, episodes[q_ep].stem, q_ep, "auto:queue", user=user)
        return True

    async def _play_next_queue_item(self, *, resume_previous: bool = False) -> bool:
        while play_queue:
            if self.shuffle_mode != SHUFFLE_OFF and len(play_queue) > 1:
                next_index = random.randrange(len(play_queue))
                next_item = play_queue.pop(next_index)
                log.info("[Queue] Shuffle picked queued item %d/%d", next_index + 1, len(play_queue) + 1)
            else:
                next_item = play_queue.pop(0)
            save_queue()

            try:
                played = await self._play_queue_item(next_item)
            except rumble_media.Superseded:
                return True
            except rumble_media.RumbleError as e:
                log.warning("[Queue] Rumble playback failed: %s", e)
                resume_previous = True
                played = False
            except Exception as e:
                log.warning("[Queue] Failed to play queued item: %s", e)
                played = False
                if next_item.get("online_episode") and self.online_continuation_paused:
                    # Failure is already surfaced on the panel. Treat it as handled,
                    # leaving remaining queued requests intact for an explicit Next.
                    return True

            if played:
                return True

        if resume_previous:
            return await self._resume_previous_local_video()

        return False

    async def prepare_for_immediate_stream_replacement(self) -> None:
        """Stop the active stream cleanly without pulling from the queue or resuming a show."""
        self.gf3_session = None
        self._cancel_rumble_request()
        if self.current_media_kind != MEDIA_KIND_STREAM:
            return

        was_spotify_stream = self.current_stream_source_type == STREAM_SOURCE_SPOTIFY

        self._cancel_spotify_end_task()
        self._cancel_stream_start_watchdog()
        self._stop_youtube_remux_bridge()
        self._stop_spotify_browser()
        spotify_tools.close_current_karaoke(invalidate_pending=True)

        try:
            async with player_lock:
                if self.player is not None:
                    self.player.stop()
        except Exception:
            pass

        if was_spotify_stream:
            self._ensure_vlc(stream_mode=False)

        self._stream_started_at = 0.0
        self._ignore_stream_end_until = 0.0
        self.last_error = None
        self._force_fresh_spotify_audio_on_next_start = True

    async def skip_stream_to_next_queued(self, expected_token: Optional[int] = None) -> bool:
        """Skip a standalone stream and take the queue or return to the interrupted show."""
        if self.gf3_session:
            await self.finish_gf3(self.gf3_session, save=True)
            return True
        token = self._playback_token if expected_token is None else expected_token
        return await self._finish_stream(token)

    def _clear_current_stream_state_after_stop(self) -> None:
        self.current_online_episode = None
        self.resume_online_episode = None
        self.online_continuation_paused = False
        """Return the player to local-TV idle state after a stream was stopped."""
        self._ensure_vlc(stream_mode=False)
        self.gf2_replay = None
        self.current_media_kind = MEDIA_KIND_SHOW
        self.current_show = None
        self.current_stream_category = None
        self.current_stream_name = None
        self.current_stream_title = None
        self.current_stream_uploader = None
        self.current_stream_url = None
        self.current_stream_original_url = None
        self.current_stream_source_type = STREAM_SOURCE_DIRECT
        self.episodes = []
        self.current_index = 0
        self._cancel_panel_progress_updates()

    def _cleanup_current_stream_before_stop(self) -> None:
        """Clean stream-only resources before either resuming local media or going idle."""
        self.gf3_session = None
        self._cancel_rumble_request()
        was_spotify_stream = self.current_stream_source_type == STREAM_SOURCE_SPOTIFY

        self._stop_youtube_remux_bridge(keep_gf2_download=True)
        self._cancel_spotify_end_task()
        self._cancel_stream_start_watchdog()
        self._stop_spotify_browser()
        spotify_tools.close_current_karaoke(invalidate_pending=True)
        self._stream_started_at = 0.0
        self._ignore_stream_end_until = 0.0
        self.last_error = None
        self._force_fresh_spotify_audio_on_next_start = True

        if was_spotify_stream:
            self._ensure_vlc(stream_mode=False)

    def _stop_vlc_media(self) -> None:
        # A rejected stream start may still have the paused local VLC list attached.
        for player in (self.list_player, self.player):
            if player is not None:
                try:
                    player.stop()
                except Exception:
                    log.warning("VLC could not stop playback", exc_info=True)

    async def _finish_stream(
        self, expected_token: int, *, advance_queue: bool = True, clear_queue_items: bool = False,
        gf3_session=None, save_gf3: bool = False, error: Optional[str] = None,
    ) -> bool:
        handoff_token = None
        try:
            async with player_lock:
                if (self.current_media_kind != MEDIA_KIND_STREAM
                        or expected_token != self._playback_token
                        or self._stream_handoff_token == expected_token
                        or self.gf3_session is not gf3_session):
                    return False

                if save_gf3:
                    self._save_gf3_progress(gf3_session, final=True)
                self._playback_token += 1
                handoff_token = self._playback_token
                self._stream_handoff_token = handoff_token
                self._cancel_pending_ui_tasks()
                if clear_queue_items:
                    clear_queue(cancel_prefetch=True)
                self._cleanup_current_stream_before_stop()
                await asyncio.to_thread(self._stop_vlc_media)
                self._discard_gf2_download()
                self.gf2_replay = None

            if advance_queue and await self._play_next_queue_item():
                return True
            resume_token = self._playback_token
            if await self._resume_previous_local_video():
                if error is not None:
                    self.last_error = error
                return True

            async with player_lock:
                if resume_token == self._playback_token and self.current_media_kind == MEDIA_KIND_STREAM:
                    last_error = self.last_error or error
                    self._reset_to_idle_state()
                    self.last_error = last_error
                    save_state(self)
            return True
        finally:
            if handoff_token is not None:
                if self._stream_handoff_token == handoff_token:
                    self._stream_handoff_token = None
                self._dispatch(_update_panel_safe(), "stream handoff")

    async def stop_stream_and_resume_local(
        self, *, clear_queue_items: bool = True, expected_token: Optional[int] = None,
    ) -> bool:
        token = self._playback_token if expected_token is None else expected_token
        return await self._finish_stream(token, advance_queue=False, clear_queue_items=clear_queue_items)

    async def stop_stream(self) -> bool:
        return await self._finish_stream(self._playback_token)

    def _should_ignore_stream_end(self) -> bool:
        if self.current_media_kind != MEDIA_KIND_STREAM:
            return False
        if self.current_stream_name == STREAM_LOADING_TITLE:
            return True

        now = time.monotonic()
        if now < self._ignore_stream_end_until:
            log.info("[Stream] Ignoring early end event during startup grace window")
            return True

        try:
            pos_ms = self.get_time_ms()
        except Exception:
            pos_ms = 0

        if not self._started_playback and pos_ms <= 0:
            log.info("[Stream] Ignoring end event before stream playback actually started")
            return True

        if pos_ms < STREAM_END_MIN_PROGRESS_MS and (now - self._stream_started_at) < STREAM_END_IGNORE_SECONDS:
            log.info("[Stream] Ignoring suspicious early end event at %s", format_ms(pos_ms))
            return True

        return False

    def submitted_stremio_state(self):
        if (
            self.current_media_kind != MEDIA_KIND_STREAM
            or self.current_stream_source_type not in {STREAM_SOURCE_DIRECT, gf2_media.DIRECT}
            or self.current_stream_category != USER_STREAMS_CATEGORY
        ):
            return None
        try:
            if not self.gf3_session and not gf2_media.is_direct_host(urlparse(self.current_stream_original_url or "").hostname):
                return None
        except ValueError:
            return None

        with self._vlc_lock:
            return self.player.get_state() if self.player is not None else vlc.State.Stopped

    def can_replay_gf2(self) -> bool:
        return (self.gf2_replay is not None and self.current_media_kind == MEDIA_KIND_STREAM
                and self.get_length_ms() > 0 and not self.is_current_youtube_live())

    async def set_gf2_replay(self, replay: gf2_media.Replay, mode: str) -> bool:
        async with player_lock:
            if self.gf2_replay is not replay or not self.can_replay_gf2() or mode not in gf2_media.REPLAY_MODES:
                return False
            replay.mode = mode
            save_state(self)
            return True

    async def _replay_gf2_at_end(self, token: int, generation: int) -> bool:
        async with player_lock:
            if token != self._playback_token or generation != self._backward_seek_generation:
                return True
            replay = self.gf2_replay
            player = self.player
            if (replay is None or replay.mode == gf2_media.REPLAY_OFF or player is None
                    or not self.can_replay_gf2() or player.get_state() != vlc.State.Ended):
                return False

            if replay.mode == gf2_media.REPLAY_ONCE:
                replay.mode = gf2_media.REPLAY_OFF
            replay.replaying = True
            token = self._begin_playback_attempt()
            self._stream_started_at = time.monotonic()
            self._ignore_stream_end_until = 0.0
            # LibVLC needs an explicit stop after EOF before it can reopen the
            # same input. Keep the media, HTTP options, and any retained bytes.
            try:
                await asyncio.to_thread(player.stop)
                if await asyncio.to_thread(player.play) == -1:
                    raise RuntimeError("VLC rejected the replay")
                self._schedule_stream_start_watchdog(self.current_stream_original_url, self._stream_started_at)
                save_state(self)
                log.info("[GF2] Replaying current video")
                self._dispatch(_update_panel_safe(), "GF2 replay")
                return True
            except Exception as exc:
                log.warning("[GF2] Replay failed: %s", exc)
        await self._finish_stream(token, error="The GF2 video could not be replayed.")
        return True

    async def _handle_end_reached(self, playback_token=None, seek_generation=None, *, signal="EndReached") -> None:
        token = self._playback_token if playback_token is None else playback_token
        generation = self._backward_seek_generation if seek_generation is None else seek_generation
        await asyncio.sleep(VLC_END_GRACE_SECONDS)
        if token != self._playback_token or generation != self._backward_seek_generation:
            return
        if self.current_media_kind == MEDIA_KIND_STREAM:
            if self._stream_handoff_token == token:
                return
            if self._backward_seek_pending or self._backward_seek_failed:
                await _update_panel_safe()
                return

            cache = self._youtube_retained_stream
            if cache is not None and cache.error:
                self.last_error = f"YouTube playback interrupted: {cache.error}"
                if self.gf2_replay is not None or self.resume_show_name:
                    await self._finish_stream(token, error=self.last_error)
                else:
                    await _update_panel_safe()
                return

            state = self.player.get_state() if self.player is not None else None
            confirmed_end = state == vlc.State.Ended and self._started_playback
            if state == vlc.State.Paused or (signal == "Ended poll" and not confirmed_end):
                return
            if not confirmed_end and self._should_ignore_stream_end():
                return

            session = self.gf3_session
            if session is not None:
                if session.playback != token or self._stremio_completion_token == token:
                    return
                self._stremio_completion_token = token
                if session.ready:
                    await self.advance_gf3_episode(session, token)
                else:
                    self.gf3_notice = f"{session.title}: ended before resume could be verified. Saved bookmark retained."
                    await self.finish_gf3(session)
                return

            if self.current_online_episode:
                if not self.online_continuation_paused:
                    await self.advance_online_episode(expected_token=token)
                await _update_panel_safe()
                return

            if confirmed_end and self.gf2_replay is not None and await self._replay_gf2_at_end(token, generation):
                return

            await self._finish_stream(token)
            return

        if self._vlc_advanced:
            self._vlc_advanced = False
            return

        if not self.current_show:
            return

        log.info("[VLC Event] End of show: %s", self.current_show)
        self._save_current_show_bookmark()
        shows = get_shows()

        if self.shuffle_mode == SHUFFLE_EPISODES:
            if self.current_show and self.current_show in shows:
                episodes = shows[self.current_show]
                ep_index = self.pick_random_episode_in_current_show()
                async with player_lock:
                    self.load_show(self.current_show, episodes, start_index=ep_index)
                log_history(self.current_show, episodes[ep_index].stem, ep_index, "auto:shuffle", user="Auto")

        elif self.shuffle_mode == SHUFFLE_SHOWS:
            show_name = self.pick_shuffle_show()
            if show_name:
                episodes = shows[show_name]
                ep_index = random.randint(0, len(episodes) - 1)
                async with player_lock:
                    self.load_show(show_name, episodes, start_index=ep_index)
                log_history(show_name, episodes[ep_index].stem, ep_index, "auto:shuffle", user="Auto")

        else:
            if play_queue:
                if not await self._play_next_queue_item() and self.current_show in shows:
                    async with player_lock:
                        self.load_show(self.current_show, shows[self.current_show], start_index=0)
                    log_history(
                        self.current_show,
                        shows[self.current_show][0].stem,
                        0,
                        "auto:ended",
                        user="Auto",
                    )
            elif self.current_show in shows:
                async with player_lock:
                    self.load_show(self.current_show, shows[self.current_show], start_index=0)
                log_history(
                    self.current_show,
                    shows[self.current_show][0].stem,
                    0,
                    "auto:ended",
                    user="Auto",
                )

        channel = await _get_tv_channel_safe()
        await _repost_panel_safe(channel)

    async def _handle_error(self, playback_token: int) -> None:
        # Ignore delayed errors from media that the user already skipped away
        # from, and collapse duplicate VLC error events for the same attempt.
        if playback_token != self._playback_token:
            return
        if self._last_error_handled_token == playback_token:
            log.debug("[VLC Event] Ignoring duplicate playback error for token %d", playback_token)
            return
        self._last_error_handled_token = playback_token
        if self.gf3_session:
            if self.gf3_session.playback == playback_token:
                await self._recover_gf3(self.gf3_session)
            return

        ep_name = self.get_current_ep_name() or "unknown file"
        try:
            current_ms = max(0, self.get_time_ms())
        except Exception:
            current_ms = 0
        started = bool(self._started_playback or current_ms >= STREAM_END_MIN_PROGRESS_MS)

        log.warning(
            "[VLC Event] Playback error on %s (show=%s, index=%d, started=%s, position=%s)",
            ep_name,
            self.current_show,
            self.current_index,
            started,
            format_ms(current_ms),
        )

        # A YouTube direct URL can be freshly resolved by yt-dlp but still fail
        # when VLC opens the signed googlevideo request.  Before falling back to
        # the normal stream watchdog/queue behavior, do one fresh resolve and one
        # fresh VLC attempt when playback never actually started.
        if self.current_media_kind == MEDIA_KIND_STREAM:
            if (
                self.current_stream_source_type == STREAM_SOURCE_YOUTUBE
                and not started
                and not (self.gf2_replay and self.gf2_replay.replaying)
                and await self._retry_youtube_startup_once("VLC playback error", playback_token)
            ):
                return
            if playback_token != self._playback_token:
                return
            if self.current_online_episode:
                self.online_continuation_paused = True
                save_state(self)
            self.last_error = f"VLC error on: {ep_name}"
            if not self.current_online_episode and (self.gf2_replay is not None or self.resume_show_name):
                await self._finish_stream(self._playback_token, error=self.last_error)
            else:
                await _update_panel_safe()
            return

        # The bounded retry/skip path below is only for local-show episodes.
        if not self.episodes:
            self.last_error = f"VLC error on: {ep_name}"
            await _update_panel_safe()
            return

        failed_show = str(self.current_show or "Unknown Show")
        failed_index = max(0, min(self.current_index, len(self.episodes) - 1))
        failed_path = Path(self.episodes[failed_index])
        failed_key = self._episode_error_key(failed_path)

        self._prune_local_error_memory()
        previous_count, previous_at = self._local_error_attempts.get(failed_key, (0, 0.0))
        if time.monotonic() - float(previous_at) >= LOCAL_PLAYBACK_ERROR_MEMORY_SECONDS:
            previous_count = 0
        attempt_count = int(previous_count) + 1
        self._local_error_attempts[failed_key] = (attempt_count, time.monotonic())

        current_shows = get_shows()
        fresh_episodes = list(current_shows.get(failed_show, []))
        file_still_in_cache = failed_show in current_shows and failed_path in fresh_episodes
        should_retry = (
            not started
            and file_still_in_cache
            and attempt_count <= LOCAL_PLAYBACK_ERROR_MAX_RETRIES
        )

        if should_retry:
            self.last_error = f"VLC could not start {failed_path.stem}. Retrying once…"
            log.warning(
                "[VLC Recovery] Retrying failed episode once in %.1fs: %s",
                LOCAL_PLAYBACK_ERROR_RETRY_DELAY_SECONDS,
                failed_path,
            )
            await _update_panel_safe()
            await asyncio.sleep(LOCAL_PLAYBACK_ERROR_RETRY_DELAY_SECONDS)

            if playback_token != self._playback_token:
                return
            if failed_key != self._current_local_episode_key():
                return
            if self._started_playback:
                self.last_error = None
                await _update_panel_safe()
                return

            async with player_lock:
                self.play_index(failed_index)
            return

        self._local_failed_until[failed_key] = time.monotonic() + LOCAL_PLAYBACK_ERROR_MEMORY_SECONDS

        reason = "failed after playback began" if started else "failed again during startup"
        if not file_still_in_cache:
            reason = "is no longer present in the refreshed library cache"

        self.last_error = f"VLC error on {failed_path.stem}; skipping this episode."
        log.warning(
            "[VLC Recovery] Episode %s; skipping after %.1fs: %s",
            reason,
            LOCAL_PLAYBACK_ERROR_SKIP_DELAY_SECONDS,
            failed_path,
        )
        await _update_panel_safe()

        if LOCAL_PLAYBACK_ERROR_SKIP_DELAY_SECONDS > 0:
            await asyncio.sleep(LOCAL_PLAYBACK_ERROR_SKIP_DELAY_SECONDS)

        await self._recover_from_local_playback_error(
            failed_show=failed_show,
            failed_path=failed_path,
            failed_index=failed_index,
            failed_token=playback_token,
        )

    async def _handle_time_changed(self) -> None:
        now = time.monotonic()
        if now - self._last_pos_save_time < POSITION_SAVE_INTERVAL:
            return
        self._last_pos_save_time = now
        if self.get_time_ms() > 0:
            save_state(self)

    def _bring_vlc_to_front(self) -> bool:
        return platform_runtime.bring_vlc_to_front(self.player, log)

    def _set_fullscreen(self) -> None:
        async def _do() -> None:
            await asyncio.sleep(FULLSCREEN_DELAY)
            if not self._started_playback or self.player is None:
                return

            try:
                self._bring_vlc_to_front()
                self.player.set_fullscreen(True)
                await asyncio.sleep(0.2)
                self._bring_vlc_to_front()
                self.player.set_fullscreen(True)
            except Exception as e:
                log.warning("Could not set VLC fullscreen: %s", e)

        old_task = self._fullscreen_task
        if old_task and not old_task.done():
            old_task.cancel()

        if self._loop and self._loop.is_running():
            self._fullscreen_task = asyncio.run_coroutine_threadsafe(_do(), self._loop)
            return

        try:
            loop = asyncio.get_running_loop()
            self._fullscreen_task = loop.create_task(_do())
        except RuntimeError:
            self.last_error = "Could not schedule fullscreen task: no running event loop"
            log.warning(self.last_error)
            self._fullscreen_task = None

    def force_fullscreen(self) -> bool:
        if self.player is None:
            return False

        try:
            brought_front = self._bring_vlc_to_front()
            self.player.set_fullscreen(True)
            self._set_fullscreen()
            log.info("Applied fullscreen fix%s", " and brought VLC to front" if brought_front else "")
            return True
        except Exception as e:
            self.last_error = f"Fullscreen fix failed: {e}"
            log.warning("Fullscreen fix failed: %s", e)
            return False

    def _stamp_nav(self) -> None:
        self._last_nav_time = time.monotonic()

    def nav_guard_active(self) -> bool:
        return (time.monotonic() - self._last_nav_time) < NAV_GUARD_SECONDS

    def play_index(self, index: int) -> None:
        self._stop_spotify_browser()
        if not self.episodes:
            return

        self._ensure_vlc(stream_mode=False)
        if self.list_player is None:
            return

        self.current_media_kind = MEDIA_KIND_SHOW
        self.current_stream_category = None
        self.current_stream_name = None
        self.current_stream_title = None
        self.current_stream_uploader = None
        self.current_stream_url = None
        self.current_stream_original_url = None
        self.current_stream_source_type = STREAM_SOURCE_DIRECT
        self._stream_started_at = 0.0
        self._ignore_stream_end_until = 0.0
        self.last_error = None
        self.current_index = max(0, min(index, len(self.episodes) - 1))
        self._stamp_nav()
        self._begin_playback_attempt()
        self._apply_target_volume()
        self.list_player.play_item_at_index(self.current_index)
        self._set_fullscreen()
        self._restart_introdb_skip_monitor()
        self._restart_panel_progress_updates()
        save_state(self)

    def load_show(self, show_name: str, episodes: List[Path], start_index: int = 0) -> bool:
        self.gf3_session = None
        self._cancel_audio_selection()
        self.current_online_episode = None
        self.resume_online_episode = None
        self.online_continuation_paused = False
        self._stop_youtube_remux_bridge()
        self._stop_spotify_browser()
        if not episodes:
            log.warning("load_show: empty list for '%s' — ignoring", show_name)
            return False

        if self.current_show != show_name:
            self._save_current_show_bookmark()

        if self.current_media_kind == MEDIA_KIND_STREAM:
            self._recreate_player(stream_mode=False)
        else:
            self._ensure_vlc(stream_mode=False)

        if self.instance is None or self.player is None or self.list_player is None:
            self.last_error = "VLC is not available"
            log.error("load_show failed: VLC is not available")
            return False

        self.current_media_kind = MEDIA_KIND_SHOW
        self.gf2_replay = None
        self.current_stream_category = None
        self.current_stream_name = None
        self.current_stream_title = None
        self.current_stream_uploader = None
        self.current_stream_url = None
        self.current_stream_original_url = None
        self.current_stream_source_type = STREAM_SOURCE_DIRECT
        self.last_error = None
        self._vlc_advanced = False
        self._started_playback = False
        self._cancel_stream_start_watchdog()

        try:
            try:
                self.list_player.stop()
            except Exception:
                pass

            media_list = self.instance.media_list_new()
            for ep in episodes:
                media_mrl = get_episode_playback_mrl(ep)
                media = self.instance.media_new(media_mrl)
                if settings.english_audio:
                    media.add_option(":audio-language=eng,en,English")
                media.add_option(":avcodec-hw=none")
                media.add_option(":no-avcodec-dr")
                media.add_option(":sub-track=-1")
                media.add_option(":no-sub-autodetect-file")
                media_list.add_media(media)

            self.list_player.set_media_list(media_list)
            self.current_show = show_name
            self.episodes = episodes
            self.current_index = max(0, min(start_index, len(episodes) - 1))
            self._stamp_nav()
            self._begin_playback_attempt()
            self._apply_target_volume()
            result = self.list_player.play_item_at_index(self.current_index)
            # Some LibVLC 3 builds return -1 after selecting and opening the item.
            if result == -1 and self.get_actual_ep_index() != self.current_index:
                raise RuntimeError("VLC rejected the selected episode")
            self._set_fullscreen()
            self._restart_introdb_skip_monitor()

            log.info(
                "Playing: %s — ep %d/%d",
                show_name,
                self.current_index + 1,
                len(episodes),
            )
            self._restart_panel_progress_updates()
            if not self._restoring_interrupted_show:
                self._clear_resume_state()
            save_state(self)

        except Exception as e:
            self.last_error = str(e)
            log.error("load_show failed: %s", e)
            return False
        return True

    def _discard_gf2_download(self) -> None:
        download = getattr(self, "_gf2_download", None)
        if download is not None:
            self._gf2_download = None
            try:
                download.cleanup()
            except OSError:
                log.warning("Could not remove the GF2 temporary download", exc_info=True)

    def _stop_youtube_remux_bridge(self, *, keep_gf2_download: bool = False) -> None:
        """Release a completed/replaced stream's retained video data and producer."""
        if not keep_gf2_download:
            self._discard_gf2_download()
        self._backward_seek_generation += 1
        self._backward_seek_pending = False
        server = self._youtube_remux_server
        process = self._youtube_remux_process
        cache = self._youtube_retained_stream
        self._youtube_retained_stream = None
        if cache is not None:
            cache.close()
            # Keep ctypes functions alive until VLC has stopped using old media.
            self._youtube_retired_streams.append(cache)

        self._youtube_remux_server = None
        self._youtube_remux_process = None
        self._youtube_remux_server_thread = None
        self._youtube_remux_stderr_thread = None
        self._youtube_remux_url = ""

        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass

        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=1.0)
            except Exception:
                pass
            for stream in (getattr(process, "stdout", None), getattr(process, "stderr", None)):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass

        if cache is not None:
            cache.join()

    @staticmethod
    def _ffmpeg_http_headers_arg(headers: Dict[str, str]) -> str:
        """Turn yt-dlp's selected-format headers into FFmpeg's HTTP -headers value."""
        if not isinstance(headers, dict):
            return ""

        # FFmpeg manages these transport headers itself. Passing them through can
        # break byte-range/reconnect behavior or cause duplicate header warnings.
        blocked = {"host", "content-length", "range", "connection", "accept-encoding"}
        lines: List[str] = []
        for key, value in headers.items():
            name = str(key or "").strip()
            header_value = str(value or "").strip()
            if not name or not header_value or name.lower() in blocked:
                continue
            lines.append(f"{name}: {header_value}")
        return "\r\n".join(lines) + ("\r\n" if lines else "")

    def _prepare_youtube_retained_stream(self, process, timeout: float) -> str:
        """Retain the producer's bytes and expose native VLC seek callbacks."""
        self._youtube_remux_process = process
        errors = []

        def drain_stderr():
            try:
                for raw in iter(process.stderr.readline, b""):
                    # Keep fixed labels only. Downloader output may include credentials.
                    line = raw.lower()
                    category = None
                    if b"http error 403" in line or b"403 forbidden" in line:
                        category = "HTTP 403"
                    elif (b"challenge solving failed" in line
                          or b"error solving " in line and b"challenge" in line):
                        category = "YouTube JavaScript challenge solver failed"
                    elif b"requested format is not available" in line:
                        category = "requested combined format unavailable"
                    if category and category not in errors:
                        errors.append(category)
            except (OSError, ValueError):
                pass

        thread = threading.Thread(target=drain_stderr, name="YouTubeTransportStderr", daemon=True)
        self._youtube_remux_stderr_thread = thread
        thread.start()
        try:
            cache = RetainedStream(process)
            self._youtube_retained_stream = cache
            cache.wait_ready(timeout)
        except Exception as exc:
            if process.poll() is not None:
                # The producer can exit before its stderr reader sees the last line.
                thread.join(timeout=0.5)
            self._stop_youtube_remux_bridge()
            categories = ", ".join(errors)
            raise RuntimeError(f"YouTube retained transport failed: {categories or exc}") from exc
        self._youtube_remux_url = "retained://youtube"
        log.info("[YouTube] Retained-data input ready; native seeking stays in the same media")
        return self._youtube_remux_url

    def _start_youtube_ytdlp_stdout_bridge(self, original_url: str) -> str:
        """Keep yt-dlp's authenticated download, retaining bytes for VLC rewind."""
        self._stop_youtube_remux_bridge()
        builder = getattr(yt_tools, "get_youtube_stdout_stream_commands", None)
        attempts = builder(original_url) if callable(builder) else []
        if not attempts:
            raise RuntimeError("No yt-dlp stdout transport command could be built")
        last_error = "yt-dlp stdout transport failed"
        for label, command in attempts:
            log.info("[YouTube] Starting retained yt-dlp transport: %s", label)
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       stdin=subprocess.DEVNULL, bufsize=0)
            try:
                return self._prepare_youtube_retained_stream(process, 15.0)
            except RuntimeError as exc:
                last_error = str(exc)
                log.warning("[YouTube] Retained yt-dlp attempt failed (%s): %s", label, last_error)
        raise RuntimeError(last_error)

    def _start_youtube_remux_bridge(
        self, video_url: str, audio_url: str,
        stream_metadata: Optional[Dict[str, str]],
    ) -> str:
        """Copy split A/V into retained Matroska; VLC seeks without reopening."""
        self._stop_youtube_remux_bridge()
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError(
                "YouTube returned separate video/audio, but ffmpeg is not installed or not on PATH"
            )

        extractor = getattr(yt_tools, "extract_playback_http_headers", None)
        video_headers: Dict[str, str] = {}
        audio_headers: Dict[str, str] = {}
        if callable(extractor):
            try:
                video_headers, audio_headers = extractor(stream_metadata or {})
            except Exception as e:
                log.debug("Could not decode yt-dlp headers for FFmpeg bridge: %s", e)

        cmd: List[str] = [
            ffmpeg,
            "-hide_banner",
            "-loglevel", "warning",
            "-nostdin",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "2",
        ]

        video_header_arg = self._ffmpeg_http_headers_arg(video_headers)
        if video_header_arg:
            cmd += ["-headers", video_header_arg]
        cmd += ["-i", video_url]

        audio_header_arg = self._ffmpeg_http_headers_arg(audio_headers or video_headers)
        if audio_header_arg:
            cmd += ["-headers", audio_header_arg]
        cmd += [
            "-i", audio_url,
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "copy",
            "-shortest",
            "-max_interleave_delta", "0",
            "-flush_packets", "1",
            "-f", "matroska",
            "pipe:1",
        ]

        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            bufsize=0,
        )
        return self._prepare_youtube_retained_stream(process, 8.0)

    def _cancel_spotify_end_task(self) -> None:
        task = self._spotify_end_task
        if task is not None:
            try:
                if hasattr(task, "cancel"):
                    task.cancel()
            except Exception:
                pass
        self._spotify_end_task = None

    def _stop_spotify_browser(self) -> None:
        """Close the Spotify Edge browser and clean up resources."""
        self._cancel_spotify_end_task()

        browser_info = getattr(self, "_spotify_browser_info", None)
        self._spotify_browser_info = None
        self._spotify_duration_ms = 0
        self._spotify_started_at = 0.0
        self._pending_spotify_audio_start_url = ""
        self._pending_spotify_audio_started_at = 0.0

        if browser_info is None:
            return

        try:
            spotify_tools.close_spotify_browser(browser_info)
            log.info("Closed Spotify browser")
        except Exception as e:
            log.warning("Could not close Spotify browser: %s", e)

    async def _finish_spotify_after(self, original_url: str, duration_ms: int) -> None:
        if duration_ms <= 0:
            return
        # This coroutine is scheduled only after VB-CABLE confirms real Spotify audio.
        # Do not add the old loading buffer here, or the bot will stop/advance late.
        wait_seconds = max(0.1, duration_ms / 1000.0)
        await asyncio.sleep(wait_seconds)
        if self.current_media_kind != MEDIA_KIND_STREAM:
            return
        if self.current_stream_source_type != STREAM_SOURCE_SPOTIFY:
            return
        if (self.current_stream_original_url or "") != original_url:
            return
        self._spotify_end_task = None
        await self.stop_stream()

    def _apply_spotify_audio_started(self, original_url: str, started_at_monotonic: float) -> None:
        """Start Spotify panel progress and auto-stop from the real VB-CABLE audio event.

        lyrics.py owns the only Spotify audio detector. It can use its own catch-up math
        for karaoke sync, but this panel/stop timer must always use the raw detection
        moment so Discord progress starts at 00:00.
        """
        try:
            started_at = float(started_at_monotonic or 0.0)
        except Exception:
            started_at = 0.0

        if started_at <= 0.0:
            started_at = time.monotonic()

        if self.current_media_kind != MEDIA_KIND_STREAM:
            self._pending_spotify_audio_start_url = original_url
            self._pending_spotify_audio_started_at = started_at
            return

        if self.current_stream_source_type != STREAM_SOURCE_SPOTIFY:
            self._pending_spotify_audio_start_url = original_url
            self._pending_spotify_audio_started_at = started_at
            return

        if (self.current_stream_original_url or "") != original_url:
            self._pending_spotify_audio_start_url = original_url
            self._pending_spotify_audio_started_at = started_at
            return

        if self._spotify_started_at > 0.0:
            return

        self._spotify_started_at = started_at
        self._stream_started_at = started_at
        self._ignore_stream_end_until = 0.0
        self._started_playback = True
        self._pending_spotify_audio_start_url = ""
        self._pending_spotify_audio_started_at = 0.0
        self._cancel_stream_start_watchdog()

        log.info(
            "Spotify audio detected; panel progress and auto-stop started at 00:00 for %s",
            self.current_stream_title or self.current_stream_name or "Spotify Track",
        )

        self._schedule_spotify_auto_stop(original_url, self._spotify_duration_ms)
        self._restart_panel_progress_updates()
        self._dispatch(_update_panel_safe())
        save_state(self)

    def _on_spotify_audio_started(self, original_url: str, started_at_monotonic: float) -> None:
        """Forward Spotify audio detection onto the Discord asyncio loop safely."""
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(
                    self._apply_spotify_audio_started,
                    original_url,
                    started_at_monotonic,
                )
                return
            except RuntimeError as e:
                log.debug("Could not forward Spotify audio-start callback to event loop: %s", e)

        # Startup/tests may not have wired a loop yet. In normal bot operation this
        # branch is not used.
        self._apply_spotify_audio_started(original_url, started_at_monotonic)

    def _schedule_spotify_auto_stop(self, original_url: str, duration_ms: int) -> None:
        self._cancel_spotify_end_task()
        if duration_ms <= 0:
            return
        coro = self._finish_spotify_after(original_url, duration_ms)
        if self._loop and self._loop.is_running():
            self._spotify_end_task = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return
        try:
            loop = asyncio.get_running_loop()
            self._spotify_end_task = loop.create_task(coro)
        except RuntimeError:
            log.warning("Could not schedule Spotify auto-stop: no running event loop")

    async def _retry_youtube_startup_once(self, reason: str, expected_token: int) -> bool:
        async with player_lock:
            if expected_token != self._playback_token or self._stream_handoff_token == expected_token:
                return False
            original_url = str(self.current_stream_original_url or "").strip()
            if not original_url or self.current_stream_source_type != STREAM_SOURCE_YOUTUBE:
                return False
            if self._started_playback:
                return False

            if self._youtube_startup_retry_url != original_url:
                self._youtube_startup_retry_url = original_url
                self._youtube_startup_retry_count = 0

            if self._youtube_startup_retry_count >= YOUTUBE_STARTUP_RETRY_MAX:
                return False

            self._youtube_startup_retry_count += 1
            attempt = self._youtube_startup_retry_count
            category = str(self.current_stream_category or self.current_stream_uploader or USER_STREAMS_CATEGORY)
            stream_name = str(self.current_stream_title or self.current_stream_name or "YouTube Stream")
            stored_metadata = {
                "title": str(self.current_stream_title or self.current_stream_name or "").strip(),
                "uploader": str(self.current_stream_uploader or self.current_stream_category or "").strip(),
            }
            stored_metadata = {key: value for key, value in stored_metadata.items() if value}

            self._cancel_stream_start_watchdog()
            try:
                if self.player is not None:
                    self.player.stop()
            except Exception:
                pass

            log.warning(
                "[YouTube Recovery] %s before startup; refreshing signed URLs and retrying (%d/%d): %s",
                reason,
                attempt,
                YOUTUBE_STARTUP_RETRY_MAX,
                original_url,
            )
            self.last_error = None

            try:
                await asyncio.to_thread(
                    self.play_stream,
                    category,
                    stream_name,
                    original_url,
                    STREAM_SOURCE_YOUTUBE,
                    None,
                    None,
                    stored_metadata,
                    True,
                    self.current_online_episode,
                    loading_token=expected_token,
                )
                return True
            except Exception as e:
                self.last_error = f"YouTube retry failed: {e}"
                log.warning("[YouTube Recovery] Fresh resolve/retry failed: %s", e)
                return False

    def _cancel_stream_start_watchdog(self) -> None:
        task = self._stream_start_watchdog_task
        if task is not None:
            try:
                if hasattr(task, "done") and not task.done():
                    task.cancel()
            except Exception:
                pass
        self._stream_start_watchdog_task = None

    def _schedule_stream_start_watchdog(self, original_url: str, started_at: float) -> None:
        self._cancel_stream_start_watchdog()
        coro = self._watch_stream_startup(original_url, started_at)
        if self._loop and self._loop.is_running():
            self._stream_start_watchdog_task = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return
        try:
            loop = asyncio.get_running_loop()
            self._stream_start_watchdog_task = loop.create_task(coro)
        except RuntimeError:
            log.warning("Could not schedule stream startup watchdog: no running event loop")

    async def _watch_stream_startup(self, original_url: str, started_at: float) -> None:
        timeout = 60 if self.gf3_session else STREAM_STARTUP_WATCHDOG_SECONDS
        await asyncio.sleep(timeout)

        if self.current_media_kind != MEDIA_KIND_STREAM:
            return
        if (self.current_stream_original_url or "") != original_url:
            return
        if abs((self._stream_started_at or 0.0) - started_at) > 0.25:
            return
        if self._started_playback:
            return

        try:
            pos_ms = self.get_time_ms()
        except Exception:
            pos_ms = 0

        if pos_ms and pos_ms >= STREAM_END_MIN_PROGRESS_MS:
            self._started_playback = True
            return

        playback_token = self._playback_token
        log.warning("[Stream] Startup watchdog: stream did not start within %.1fs: %s", STREAM_STARTUP_WATCHDOG_SECONDS, original_url)

        if self.gf3_session is not None:
            self._stream_start_watchdog_task = None
            await self._recover_gf3(self.gf3_session)
            return

        if (self.current_stream_source_type == STREAM_SOURCE_YOUTUBE
                and not (self.gf2_replay and self.gf2_replay.replaying)):
            # This coroutine is the watchdog currently stored in the slot. Clear
            # the slot before play_stream() starts the replacement attempt so it
            # does not cancel the coroutine that is performing the recovery.
            self._stream_start_watchdog_task = None
            if await self._retry_youtube_startup_once("startup watchdog timeout", playback_token):
                return
            if playback_token != self._playback_token:
                return

        if self.current_online_episode:
            self.online_continuation_paused = True
            self.last_error = "YouTube episode did not start after retry. Select an episode or press Next to continue."
            save_state(self)
            await _update_panel_safe()
            return

        self._stream_start_watchdog_task = None
        await self._finish_stream(playback_token, error="The stream did not start.")

    async def start_stream(
        self, category: str, name: str, url: str, source_type: str = "",
        prefetched=None, spotify_prefetched=None, youtube_metadata=None,
        *, gf2_replay: Optional[str] = None, recover: bool = True,
    ) -> Optional[int]:
        """Start VLC independently of the Discord panel update."""
        token = None
        try:
            async with player_lock:
                token = self.begin_stream_loading(category, name, url, source_type, gf2_replay=gf2_replay)
                self._dispatch(_update_panel_safe(), "stream loading")
                return await asyncio.to_thread(
                    self.play_stream, category, name, url, source_type,
                    prefetched, spotify_prefetched, youtube_metadata,
                    gf2_replay=gf2_replay, loading_token=token,
                )
        except Exception:
            if recover and token is not None:
                await self._finish_stream(token, error=self.last_error)
            raise

    def begin_stream_loading(
        self,
        category: str,
        stream_name: str,
        stream_url: str,
        source_type: str = "",
        online_episode: Optional[Dict[str, str]] = None,
        *,
        gf2_replay: Optional[str] = None,
    ) -> int:
        self._cancel_audio_selection()
        self.gf3_session = None
        self._switch_online_context(online_episode)
        self._playback_token += 1
        self._cancel_stream_start_watchdog()
        if self.current_media_kind == MEDIA_KIND_SHOW:
            self._capture_resume_from_current_show()

        display_category = str(category or USER_STREAMS_CATEGORY).strip() or USER_STREAMS_CATEGORY
        display_name = str(stream_name or STREAM_LOADING_TITLE).strip() or STREAM_LOADING_TITLE
        normalized_source_type = str(source_type or "").strip().lower()
        if normalized_source_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE, STREAM_SOURCE_SPOTIFY} | gf2_media.SOURCES:
            if spotify_tools.is_spotify_url(stream_url):
                normalized_source_type = STREAM_SOURCE_SPOTIFY
            elif yt_tools.is_youtube_url(stream_url):
                normalized_source_type = STREAM_SOURCE_YOUTUBE
            else:
                normalized_source_type = STREAM_SOURCE_DIRECT

        self._cancel_introdb_skip_monitor()
        self.current_media_kind = MEDIA_KIND_STREAM
        self.current_show = f"Stream · {STREAM_LOADING_TITLE}"
        self.current_stream_category = display_category
        self.current_stream_name = STREAM_LOADING_TITLE
        self.current_stream_title = STREAM_LOADING_TITLE
        self._overlay_metadata = {}
        self.current_stream_uploader = display_category
        self.current_stream_url = None
        self.current_stream_original_url = stream_url
        self.current_stream_source_type = normalized_source_type
        self.gf2_replay = gf2_media.Replay(gf2_replay) if gf2_replay in gf2_media.REPLAY_MODES else None
        self.last_error = None
        self._vlc_advanced = False
        self._started_playback = False
        self._stream_started_at = 0.0
        self._ignore_stream_end_until = 0.0
        self.episodes = []
        self.current_index = 0
        self._stamp_nav()
        self._restart_panel_progress_updates()
        save_state(self)
        return self._playback_token

    def _cancel_rumble_request(self) -> None:
        self._rumble_request += 1
        self.rumble_loading = False
        self._rumble_startup_token = None

    def _rumble_video_state(self, token):
        with self._vlc_lock:
            if token != self._playback_token or token != self._rumble_startup_token or self.player is None:
                raise rumble_media.Superseded("A newer playback request replaced this Rumble selection.")
            state = self.player.get_state()
            if state in (vlc.State.Error, vlc.State.Ended):
                raise rumble_media.RumbleError("VLC could not open the Rumble stream.")
            return state == vlc.State.Playing and bool(self.player.has_vout())

    async def start_rumble(self, category, name, url, *, recover=True, gf2_replay=None) -> rumble_media.Playback:
        self._rumble_request += 1
        request, previous_token = self._rumble_request, self._playback_token
        self.rumble_loading = True
        token = None
        self._dispatch(_update_panel_safe(), "Rumble loading")
        try:
            playback = await asyncio.to_thread(rumble_media.resolve, url)
            async with player_lock:
                if request != self._rumble_request or previous_token != self._playback_token:
                    raise rumble_media.Superseded("A newer playback request replaced this Rumble selection.")
                try:
                    token = await asyncio.to_thread(self.play_stream, category, name, url,
                                                    rumble_playback=playback, gf2_replay=gf2_replay)
                except Exception as exc:
                    if self._rumble_startup_token == self._playback_token:
                        token = self._playback_token
                    raise rumble_media.RumbleError("VLC could not open the Rumble stream.") from exc
            deadline = time.monotonic() + STREAM_STARTUP_WATCHDOG_SECONDS
            while time.monotonic() < deadline:
                if await asyncio.to_thread(self._rumble_video_state, token):
                    if token != self._playback_token or token != self._rumble_startup_token:
                        raise rumble_media.Superseded("A newer playback request replaced this Rumble selection.")
                    self._rumble_startup_token = None
                    log.info("[Rumble] VLC started playback")
                    return playback
                await asyncio.sleep(0.15)
            raise rumble_media.RumbleError("VLC did not start the Rumble stream in time.")
        except rumble_media.Superseded:
            raise
        except rumble_media.RumbleError as exc:
            if token is None and (request != self._rumble_request or previous_token != self._playback_token):
                raise rumble_media.Superseded("A newer playback request replaced this Rumble selection.") from None
            if token is not None:
                async with player_lock:
                    if token != self._playback_token or token != self._rumble_startup_token:
                        raise rumble_media.Superseded("A newer playback request replaced this Rumble selection.") from None
                    self._playback_token += 1
                    if self.player is not None:
                        try:
                            await asyncio.to_thread(self.player.stop)
                        except Exception:
                            log.warning("VLC cleanup after failed Rumble startup did not finish", exc_info=True)
                    resume_online_episode = self.resume_online_episode
                    self._clear_current_stream_state_after_stop()
                    self.resume_online_episode = resume_online_episode
                    self._started_playback = False
                    self._rumble_startup_token = None
                    save_state(self)
                if recover and await self._play_next_queue_item(resume_previous=True):
                    raise
            self.last_error = str(exc)
            raise
        finally:
            if request == self._rumble_request:
                self.rumble_loading = False
            self._dispatch(_update_panel_safe(), "Rumble startup result")

    @staticmethod
    def log_rumble_start(category, name, url, playback, trigger, user="Auto") -> None:
        title = playback.title or name
        log_history(f"Stream · {category}", title, 0, trigger, user=user,
                    stream_url=url, stream_original_url=url, stream_source_type=STREAM_SOURCE_DIRECT,
                    stream_category=category, stream_title=title, stream_uploader=playback.uploader)

    def play_stream(
        self,
        category: str,
        stream_name: str,
        stream_url: str,
        source_type: str = "",
        prefetched: Optional[Tuple[str, str, Optional[str], Dict[str, str]]] = None,
        spotify_prefetched: Optional[Dict[str, Any]] = None,
        youtube_metadata: Optional[Dict[str, str]] = None,
        youtube_startup_retry: bool = False,
        online_episode: Optional[Dict[str, str]] = None,
        rumble_playback: Optional[rumble_media.Playback] = None,
        *,
        gf2_replay: Optional[str] = None,
        loading_token: Optional[int] = None,
    ) -> Optional[int]:
        if loading_token is not None and loading_token != self._playback_token:
            return None
        if rumble_playback is None and rumble_media.handles(stream_url):
            raise rumble_media.RumbleError("Rumble playback requires a resolved video stream.")
        self._cancel_audio_selection()
        if not youtube_startup_retry:
            self._switch_online_context(online_episode)
        if self.current_media_kind == MEDIA_KIND_SHOW:
            self._capture_resume_from_current_show()
        self._cancel_introdb_skip_monitor()
        self.last_error = None
        self._vlc_advanced = False
        self._started_playback = False
        self._cancel_stream_start_watchdog()

        gf2_download = None
        try:
            normalized_source_type = str(source_type or "").strip().lower()
            if normalized_source_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE, STREAM_SOURCE_SPOTIFY} | gf2_media.SOURCES:
                if spotify_tools.is_spotify_url(stream_url):
                    normalized_source_type = STREAM_SOURCE_SPOTIFY
                elif yt_tools.is_youtube_url(stream_url):
                    normalized_source_type = STREAM_SOURCE_YOUTUBE
                else:
                    normalized_source_type = STREAM_SOURCE_DIRECT

            if not youtube_startup_retry:
                mode = gf2_replay
                if mode not in gf2_media.REPLAY_MODES and normalized_source_type in gf2_media.SOURCES:
                    mode = gf2_media.default_replay(stream_url)
                if self.gf3_session or self.current_online_episode or mode not in gf2_media.REPLAY_MODES:
                    self.gf2_replay = None
                elif self.gf2_replay is None or loading_token is None:
                    self.gf2_replay = gf2_media.Replay(mode)

            if normalized_source_type == STREAM_SOURCE_YOUTUBE and not youtube_startup_retry:
                self._youtube_startup_retry_count = 0
                self._youtube_startup_retry_url = str(stream_url or "").strip()
            elif normalized_source_type != STREAM_SOURCE_YOUTUBE:
                self._youtube_startup_retry_count = 0
                self._youtube_startup_retry_url = ""

            if normalized_source_type == STREAM_SOURCE_SPOTIFY:
                self._release_vlc()

                require_fresh_audio = bool(getattr(self, "_force_fresh_spotify_audio_on_next_start", False))
                self._force_fresh_spotify_audio_on_next_start = False
                self._pending_spotify_audio_start_url = ""
                self._pending_spotify_audio_started_at = 0.0

                spotify_playback_reference_started_at = time.monotonic()

                def _spotify_audio_started_callback(started_at_monotonic: float) -> None:
                    self._on_spotify_audio_started(stream_url, started_at_monotonic)

                spotify_playback = spotify_tools.prepare_spotify_playback(
                    stream_url,
                    fallback_name=stream_name or "Spotify Track",
                    spotify_prefetched=spotify_prefetched if isinstance(spotify_prefetched, dict) else {},
                    karaoke_enabled=KARAOKE_ENABLED,
                    playback_reference_started_at=spotify_playback_reference_started_at,
                    require_fresh_audio=require_fresh_audio,
                    on_audio_start=_spotify_audio_started_callback,
                )

                display_title = str(spotify_playback.get("display_title") or stream_name or "Spotify Track").strip() or "Spotify Track"
                artists = str(spotify_playback.get("artists") or "Spotify").strip() or "Spotify"
                try:
                    duration_ms = int(spotify_playback.get("duration_ms") or 0)
                except Exception:
                    duration_ms = 0

                spotify_open_url = str(spotify_playback.get("open_url") or "").strip()
                if not spotify_open_url:
                    raise RuntimeError("sptfy_core.py did not return a Spotify open_url")

                self._spotify_browser_info = spotify_playback.get("browser_info")

                self.current_media_kind = MEDIA_KIND_STREAM
                self.current_stream_category = artists
                self.current_show = f"Spotify · {artists}"
                self.current_stream_name = display_title
                self.current_stream_title = display_title
                self.current_stream_uploader = artists
                self.current_stream_url = spotify_open_url
                self.current_stream_original_url = stream_url
                self.current_stream_source_type = STREAM_SOURCE_SPOTIFY
                self._stream_started_at = 0.0
                self._ignore_stream_end_until = 0.0
                self._spotify_started_at = 0.0
                self._spotify_duration_ms = duration_ms
                self._started_playback = False
                self.episodes = []
                self.current_index = 0
                self._stamp_nav()

                # The lyrics module is the single source of truth for Spotify audio start.
                # If it detected audio while Edge was still opening, apply the pending marker now.
                if (
                    self._pending_spotify_audio_start_url == stream_url
                    and self._pending_spotify_audio_started_at > 0.0
                ):
                    pending_started_at = self._pending_spotify_audio_started_at
                    self._pending_spotify_audio_start_url = ""
                    self._pending_spotify_audio_started_at = 0.0
                    self._apply_spotify_audio_started(stream_url, pending_started_at)
                elif not KARAOKE_ENABLED:
                    # If karaoke/audio detection is disabled, fall back to starting progress now.
                    self._apply_spotify_audio_started(stream_url, time.monotonic())

                log.info("Playing Spotify track through sptfy_core.py: %s — %s", artists, display_title)
                self._restart_panel_progress_updates()
                save_state(self)
                return


            spotify_tools.close_current_karaoke(invalidate_pending=True)

            stored_youtube_metadata = youtube_metadata if isinstance(youtube_metadata, dict) else {}

            if rumble_playback is not None:
                self._cancel_spotify_end_task()
                self._stop_youtube_remux_bridge()
                resolved_url, resolved_source_type, resolved_audio_url = rumble_playback.url, STREAM_SOURCE_DIRECT, None
                stream_metadata = {"title": rumble_playback.title, "uploader": rumble_playback.uploader}
            elif normalized_source_type in gf2_media.SOURCES:
                resolved_url, gf2_download = gf2_media.prepare(stream_url, normalized_source_type)
                resolved_source_type, resolved_audio_url, stream_metadata = normalized_source_type, None, {}
            elif prefetched is not None:
                resolved_url, resolved_source_type, resolved_audio_url, stream_metadata = prefetched
                stream_metadata = _merge_youtube_metadata(stream_metadata, stored_youtube_metadata)
            else:
                resolved_url, resolved_source_type, resolved_audio_url, stream_metadata = _resolve_youtube_stream_url_with_metadata(
                    stream_url,
                    source_type,
                    stored_youtube_metadata,
                )

            self._stop_spotify_browser()
            self._recreate_player(stream_mode=True)
            self._discard_gf2_download()

            if self.instance is None or self.player is None:
                raise RuntimeError("VLC is not available")

            playback_url = resolved_url
            using_youtube_remux = (
                resolved_source_type == STREAM_SOURCE_YOUTUBE
                and bool(resolved_audio_url)
            )
            if using_youtube_remux:
                try:
                    playback_url = self._start_youtube_remux_bridge(
                        resolved_url,
                        str(resolved_audio_url),
                        stream_metadata,
                    )
                except Exception as bridge_error:
                    # Current YouTube behavior can return perfectly valid-looking
                    # split video/audio URLs that immediately 403 when FFmpeg opens
                    # them.  The sustained transport test proved that forcing mweb
                    # and letting yt-dlp download one combined A/V format itself is
                    # reliable for the same failing video.  Switch transports here,
                    # before VLC ever sees the bad signed URLs.
                    original_youtube_url = str(stream_url or "").strip()
                    if not (
                        resolved_source_type == STREAM_SOURCE_YOUTUBE
                        and original_youtube_url
                    ):
                        raise

                    bridge_error_text = str(bridge_error or "")
                    is_403_failure = "403" in bridge_error_text.lower() or "forbidden" in bridge_error_text.lower()
                    if is_403_failure:
                        log.warning(
                            "[YouTube 403 Fallback] Split GoogleVideo transport was rejected; "
                            "switching immediately to mweb + POT combined yt-dlp stdout: %s",
                            bridge_error,
                        )
                    else:
                        log.warning(
                            "[YouTube Transport Fallback] Split YouTube remux failed; "
                            "trying the mweb + POT combined yt-dlp stdout transport: %s",
                            bridge_error,
                        )

                    try:
                        playback_url = self._start_youtube_ytdlp_stdout_bridge(
                            original_youtube_url
                        )
                        # The localhost bridge is now the playback source.  Mark it
                        # as a bridge so VLC does not receive stale GoogleVideo HTTP
                        # headers from the earlier split-format resolve.
                        using_youtube_remux = True
                        resolved_audio_url = None
                        log.info(
                            "[YouTube 403 Fallback] mweb + POT combined yt-dlp stdout "
                            "produced media; starting VLC on localhost bridge"
                        )
                    except Exception as stdout_bridge_error:
                        # Do not fall through to the old mweb direct-URL retry or
                        # web_safari HLS ladder.  Those transports were specifically
                        # disproven by the latest diagnostics and only add latency.
                        log.error(
                            "[YouTube 403 Fallback] mweb + POT combined yt-dlp stdout "
                            "also failed: %s",
                            stdout_bridge_error,
                        )
                        raise RuntimeError(
                            "YouTube split playback failed and the mweb combined "
                            f"stdout fallback also failed: {stdout_bridge_error}"
                        ) from stdout_bridge_error

            if playback_url == "retained://youtube":
                media = self._youtube_retained_stream.new_media(self.instance, vlc)
            else:
                media = self.instance.media_new(playback_url)
            if settings.english_audio:
                media.add_option(":audio-language=eng,en,English")
            media.add_option(":input-repeat=0")
            media.add_option(":network-caching=8000")
            media.add_option(":live-caching=8000")
            media.add_option(":file-caching=3000")
            media.add_option(":avcodec-hw=none")
            media.add_option(":no-avcodec-dr")
            media.add_option(":sub-track=-1")
            media.add_option(":no-sub-autodetect-file")

            # Combined YouTube formats still go directly to VLC and need yt-dlp's
            # HTTP context. Split formats are fetched by FFmpeg instead, with the
            # exact per-format headers, so VLC only sees localhost.
            if resolved_source_type == STREAM_SOURCE_YOUTUBE and not using_youtube_remux:
                _apply_youtube_http_headers_to_vlc_media(media, stream_metadata)

            self.player.set_media(media)
            self._gf2_download = gf2_download
            self.current_media_kind = MEDIA_KIND_STREAM
            youtube_title = str(stream_metadata.get("title") or "").strip()
            youtube_uploader = str(stream_metadata.get("uploader") or "").strip()
            online_ep = online_catalog.catalog.get(self.current_online_episode["episode_id"]) if self.current_online_episode else None
            display_title = online_catalog.display(online_ep) if online_ep else (youtube_title or stream_name)

            self.current_stream_category = youtube_uploader or category
            self.current_show = online_catalog.SHOW_NAME if online_ep else f"Stream · {self.current_stream_category}"
            if online_ep:
                self.current_stream_category = online_catalog.SHOW_NAME
            self.current_stream_name = display_title
            self.current_stream_title = display_title
            self.current_stream_uploader = youtube_uploader or category
            self.current_stream_url = stream_url if gf2_download is not None or rumble_playback else playback_url
            self.current_stream_original_url = stream_url
            self.current_stream_source_type = resolved_source_type
            self._overlay_metadata = stream_metadata
            self._stream_started_at = time.monotonic()
            self._ignore_stream_end_until = self._stream_started_at + STREAM_END_IGNORE_SECONDS
            if rumble_playback is None:
                self._schedule_stream_start_watchdog(stream_url, self._stream_started_at)
            self.episodes = []
            self.current_index = 0
            self._stamp_nav()
            token = self._begin_playback_attempt(reuse_token=loading_token is not None)
            if rumble_playback is not None:
                self._rumble_startup_token = token
            self._apply_target_volume()
            if self.player.play() == -1:
                self._cancel_stream_start_watchdog()
                raise RuntimeError("VLC rejected the stream.")
            self._set_fullscreen()

            log.info(
                "Opening stream: %s / %s (%s%s)",
                self.current_stream_category,
                self.current_stream_name,
                resolved_source_type,
                " + FFmpeg live remux" if using_youtube_remux else (" + separate audio" if resolved_audio_url else ""),
            )
            self._restart_panel_progress_updates()
            save_state(self)
            return token
        except Exception as e:
            if gf2_download is not None:
                gf2_download.cleanup()
                self._gf2_download = None
            self.last_error = str(e)
            restore_like_startup = _startup_restore_matches_saved_stream(category, stream_name, stream_url, source_type)
            if restore_like_startup and not self.current_online_episode and rumble_playback is None:
                self.current_media_kind = MEDIA_KIND_SHOW
                self.current_show = None
                self.current_stream_category = None
                self.current_stream_name = None
                self.current_stream_title = None
                self.current_stream_uploader = None
                self.current_stream_url = None
                self.current_stream_original_url = None
                self.current_stream_source_type = STREAM_SOURCE_DIRECT
                self.gf2_replay = None
                self.episodes = []
                self.current_index = 0
                log.warning("play_stream restore skipped during startup: %s", e)
                return
            log.error("play_stream failed: %s", e)
            raise

    def restore_position(
        self, position_ms: int, *, bookmark: bool = False, confirm: bool = False,
    ) -> Optional[asyncio.Task]:
        if self.current_media_kind == MEDIA_KIND_STREAM or self.player is None:
            return None
        if not confirm and position_ms < (1 if bookmark else POSITION_MIN_RESTORE_MS):
            return None

        if self._restore_task and not self._restore_task.done():
            self._restore_task.cancel()

        token = self._playback_token
        episode_index = self.current_index
        player = self.player

        def current() -> bool:
            return (token == self._playback_token and self.player is player
                    and self.current_media_kind == MEDIA_KIND_SHOW)

        async def _do() -> bool:
            for _ in range(40 if confirm else 16):
                await asyncio.sleep(0.2 if confirm else 0.5)
                if not current():
                    return False
                if not self._started_playback:
                    continue
                if bookmark and self.get_actual_ep_index() != episode_index:
                    continue
                if confirm and position_ms == 0:
                    return True
                if bookmark and not player.is_seekable():
                    continue
                duration = player.get_length()
                if duration <= 0:
                    continue
                if not bookmark and position_ms >= duration - POSITION_END_MARGIN_MS:
                    log.info("Saved position near end; starting from the beginning")
                    return False

                target = min(position_ms, duration - 1)
                if player.set_time(target) == -1:
                    continue
                if confirm:
                    for _ in range(15):
                        await asyncio.sleep(0.1)
                        if not current() or self.get_actual_ep_index() != episode_index:
                            return False
                        if abs(player.get_time() - target) <= 1000:
                            break
                    else:
                        return False
                log.info("Restored position: %s", format_ms(target))
                return True
            log.warning("Could not restore position; VLC did not report the requested episode as ready")
            return False

        self._restore_task = asyncio.create_task(_do())
        return self._restore_task

    def next_episode(self) -> None:
        if self.current_media_kind == MEDIA_KIND_STREAM:
            return
        if self.player is None or self.list_player is None:
            return
        if not self.episodes:
            return
        if self.current_index < len(self.episodes) - 1:
            self.play_index(self.current_index + 1)
        else:
            self.play_index(0)

    def prev_episode(self) -> None:
        if self.current_media_kind == MEDIA_KIND_STREAM:
            return
        if self.player is None or self.list_player is None:
            return
        if self.current_index > 0:
            self.play_index(self.current_index - 1)

    def toggle_pause(self) -> None:
        if self.current_media_kind == MEDIA_KIND_STREAM and self.current_stream_source_type == STREAM_SOURCE_SPOTIFY:
            return
        with self._vlc_lock:
            if self.player is None:
                return
            self.player.pause()
        save_state(self)

    def is_current_youtube_live(self) -> bool:
        return (
            self.current_media_kind == MEDIA_KIND_STREAM
            and self.current_stream_source_type == STREAM_SOURCE_YOUTUBE
            and self._overlay_metadata.get("live_status") == "is_live"
        )

    def get_seek_status(self) -> Dict[str, Any]:
        """Return whether the current media can be seeked and why.

        Local episodes are seekable once VLC reports a duration. Stream media
        must also report itself as seekable, which allows YouTube videos, direct
        files, and VOD playlists while rejecting true live streams. Spotify is
        controlled by an external browser and therefore cannot be seeked here.
        """
        status: Dict[str, Any] = {
            "available": False,
            "reason": "Nothing is playing.",
            "current_ms": 0,
            "length_ms": 0,
            "media_kind": self.current_media_kind,
            "source_type": self.current_stream_source_type or "",
        }

        if not self.current_show:
            return status

        if (
            self.current_media_kind == MEDIA_KIND_STREAM
            and self.current_stream_source_type == STREAM_SOURCE_SPOTIFY
        ):
            status["current_ms"] = self.get_time_ms()
            status["length_ms"] = self.get_length_ms()
            status["reason"] = (
                f"Spotify playback is controlled by {SPOTIFY_BROWSER_LABEL}, "
                "so VLC cannot change its position."
            )
            return status

        if self.is_current_youtube_live():
            status["current_ms"] = self.get_time_ms()
            status["reason"] = "Seeking is unavailable during a YouTube live stream."
            return status

        with self._vlc_lock:
            if self.player is None:
                status["reason"] = "The VLC player is not ready yet."
                return status

            try:
                current_ms = max(0, int(self.player.get_time()))
            except Exception:
                current_ms = 0

            length_ms = self.get_length_ms()

            status["current_ms"] = current_ms
            status["length_ms"] = length_ms

            if length_ms <= 0:
                if (
                    self.current_media_kind == MEDIA_KIND_STREAM
                    and (
                        self.current_stream_title == STREAM_LOADING_TITLE
                        or self.current_stream_name == STREAM_LOADING_TITLE
                    )
                ):
                    status["reason"] = "The stream is still loading. Try Seek again in a moment."
                elif self.current_media_kind == MEDIA_KIND_STREAM:
                    status["reason"] = (
                        "This source is live or does not provide a seekable duration."
                    )
                else:
                    status["reason"] = "VLC has not reported the video duration yet."
                return status

            # Local files are reliably seekable once their duration is known.
            # Streams need VLC's seekable flag as well so true live sources are
            # not presented as VOD merely because they expose a temporary length.
            if self.current_media_kind == MEDIA_KIND_STREAM:
                try:
                    is_seekable = bool(self.player.is_seekable())
                except Exception:
                    is_seekable = False

                if not is_seekable:
                    status["reason"] = (
                        "VLC reports that this stream is live or does not support seeking."
                    )
                    return status

            status["available"] = True
            status["reason"] = ""
            return status

    def seek_to_ms(self, target_ms: int) -> int:
        """Seek to an absolute position and return the requested VLC position."""
        status = self.get_seek_status()
        if not bool(status.get("available")):
            raise RuntimeError(str(status.get("reason") or "Seeking is unavailable."))

        length_ms = max(0, int(status.get("length_ms") or 0))
        if length_ms <= 0:
            raise RuntimeError("The current media has no seekable duration.")

        try:
            requested_ms = int(target_ms)
        except Exception as e:
            raise ValueError("Seek position must be a number of milliseconds.") from e

        # Keep a tiny margin before the exact end so VLC does not immediately
        # interpret an intentional seek as an end-of-media event.
        maximum_ms = max(0, length_ms - 1000)
        clamped_ms = max(0, min(maximum_ms, requested_ms))

        backward_youtube = (
            self.current_media_kind == MEDIA_KIND_STREAM
            and self.current_stream_source_type == STREAM_SOURCE_YOUTUBE
            and clamped_ms < int(status.get("current_ms") or 0)
        )
        if self._backward_seek_pending:
            raise RuntimeError("A backward seek is still buffering. Please wait.")
        self._backward_seek_generation += 1
        self._backward_seek_pending = backward_youtube
        self._backward_seek_failed = False
        log.info("[Seek] transport=%s current_ms=%s target_ms=%s token=%s backward=%s",
                 "retained" if self._youtube_retained_stream else self.current_stream_source_type,
                 status.get("current_ms"), clamped_ms, self._playback_token, backward_youtube)
        with self._vlc_lock:
            if self.player is None:
                self._backward_seek_pending = False
                self._backward_seek_failed = backward_youtube
                raise RuntimeError("The VLC player is no longer available.")
            try:
                result = self.player.set_time(clamped_ms)
            except Exception:
                self._backward_seek_pending = False
                self._backward_seek_failed = backward_youtube
                raise
            if result == -1:
                self._backward_seek_pending = False
                self._backward_seek_failed = backward_youtube
                raise RuntimeError("VLC rejected the seek request for this source.")

        return clamped_ms

    async def async_seek_to_ms(self, target_ms: int) -> int:
        async with player_lock:
            paused = self.is_paused()
            target = self.seek_to_ms(target_ms)
            generation = self._backward_seek_generation
            token = self._playback_token
            pending = self._backward_seek_pending
        if not pending:
            return target
        deadline = time.monotonic() + YOUTUBE_BACKWARD_SEEK_TIMEOUT_SECONDS
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(0.1)
                if token != self._playback_token or generation != self._backward_seek_generation:
                    raise RuntimeError("Playback changed before the seek completed.")
                cache = self._youtube_retained_stream
                if cache is not None and cache.error:
                    raise RuntimeError(f"YouTube download interrupted: {cache.error}")
                position = self.get_time_ms()
                with self._vlc_lock:
                    state = self.player.get_state() if self.player else vlc.State.Stopped
                at_target = abs(position - target) <= 2000
                resumed = state == vlc.State.Paused if paused else (
                    state == vlc.State.Playing and position >= target + 100
                )
                if at_target and resumed:
                    self._backward_seek_pending = False
                    self.last_error = None
                    log.info("[Seek] Backward seek confirmed target_ms=%d observed_ms=%d token=%d",
                             target, position, token)
                    return target
            raise RuntimeError("Backward seek did not resume playback. The video has not been advanced.")
        except (Exception, asyncio.CancelledError) as exc:
            if token == self._playback_token and generation == self._backward_seek_generation:
                self._backward_seek_pending = False
                self._backward_seek_failed = True
                self.last_error = str(exc) or "Backward seek was cancelled."
                log.warning("[Seek] Backward seek failed target_ms=%d token=%d", target, token)
                await _update_panel_safe()
            raise

    async def async_seek_relative(self, seconds: int) -> int:
        return await self.async_seek_to_ms(self.get_time_ms() + int(float(seconds) * 1000))

    def seek_relative(self, seconds: int) -> int:
        """Seek relative to the current position and return the new position."""
        status = self.get_seek_status()
        if not bool(status.get("available")):
            raise RuntimeError(str(status.get("reason") or "Seeking is unavailable."))

        current_ms = max(0, int(status.get("current_ms") or 0))
        try:
            offset_ms = int(float(seconds) * 1000)
        except Exception as e:
            raise ValueError("Seek offset must be a number of seconds.") from e
        return self.seek_to_ms(current_ms + offset_ms)

    def _volume_category(self) -> str:
        return "stream" if self.current_media_kind == MEDIA_KIND_STREAM else "local"

    def _vlc_volume(self) -> int:
        if self._audio_filter_active:
            self._stream_gain.set(self._session_volumes["stream"])
            if self._stream_gain.processing:
                return 100
        return min(100, self.get_volume())

    def stream_normalization_available(self) -> bool:
        return self._stream_gain.available and self._normalization_failed_token != self._playback_token

    def set_volume(self, pct: int) -> None:
        if self.current_media_kind == MEDIA_KIND_STREAM and self.current_stream_source_type == STREAM_SOURCE_SPOTIFY:
            return
        category = self._volume_category()
        ceiling = 200 if category == "stream" else 100
        self._session_volumes[category] = tv_settings.bounded(pct, ceiling, self.get_volume())
        self._apply_target_volume()

    def get_volume(self) -> int:
        return self._session_volumes[self._volume_category()]

    def get_effective_volume(self) -> int:
        requested = self.get_volume()
        if self._volume_category() == "stream" and not (
            self._audio_filter_active and self._stream_gain.processing
        ):
            return min(100, requested)
        return requested

    def adjust_mode_volume(self, delta: int):
        with self._vlc_lock:
            category = self._volume_category()
            label = "Stream" if category == "stream" else "Local"
            if category == "stream" and self.current_stream_source_type == STREAM_SOURCE_SPOTIFY:
                return ("Spotify", None, False)
            self.set_volume(self.get_volume() + delta)
            player, token = self.player, self._playback_token
            expected = self._vlc_volume()
            if player is None:
                return (label, expected, True)

        actual = -1
        for attempt in range(16):
            with self._vlc_lock:
                if player is not self.player or token != self._playback_token or category != self._volume_category():
                    return (label, None, False)
                try:
                    actual = player.audio_get_volume()
                except Exception:
                    actual = -1
                if actual == expected:
                    applied = self.get_volume() if self._audio_filter_active and self._stream_gain.processing else actual
                    return (label, applied, True)
            if attempt < 15:
                time.sleep(0.04)
        return (label, actual if actual >= 0 else None, False)

    def overlay_snapshot(self, preferences):
        with self._vlc_lock:
            if (self.player is None or not self._started_playback or self.current_online_episode
                    or self.current_media_kind != MEDIA_KIND_STREAM
                    or self.current_stream_source_type == STREAM_SOURCE_SPOTIFY):
                return None
            if self.player.get_state() not in (vlc.State.Playing, vlc.State.Paused, vlc.State.Buffering):
                return None
            source = source_for(self.current_stream_original_url, self._overlay_metadata, preferences)
            if source is not None:
                if (source[0] == "chat" and preferences.chat_layout == "side" and
                        self._fullscreen_task is not None and not self._fullscreen_task.done()):
                    return None
                return ((self._playback_token, source), self.get_time_ms())
        return None

    def get_state(self):
        with self._vlc_lock:
            if self.list_player is None:
                return vlc.State.Stopped
            try:
                return self.list_player.get_state()
            except Exception:
                return vlc.State.Stopped

    async def shutdown(self) -> None:
        """Persist playback and release browser, karaoke, task, and VLC resources."""
        try:
            self._save_current_show_bookmark()
            save_state(self)
        except Exception as e:
            log.warning("Could not save final playback state during shutdown: %s", e)

        self._cancel_pending_ui_tasks()
        self._cancel_panel_progress_updates()
        self._cancel_introdb_skip_monitor()
        self._cancel_stream_start_watchdog()
        self._cancel_spotify_end_task()
        self._stop_youtube_remux_bridge()
        caption_task = self._clear_youtube_caption()
        if caption_task is not None:
            await asyncio.gather(caption_task, return_exceptions=True)

        try:
            spotify_tools.close_current_karaoke(invalidate_pending=True)
        except Exception as e:
            log.debug("Could not close karaoke during shutdown: %s", e)

        try:
            await asyncio.to_thread(self._release_vlc)
        except Exception as e:
            log.warning("Could not release VLC cleanly during shutdown: %s", e)
        finally:
            self._stream_gain.close()
            self._loop = None

    def is_paused(self) -> bool:
        with self._vlc_lock:
            if self.player is None:
                return False
            try:
                return self.player.get_state() == vlc.State.Paused
            except Exception:
                return False

    def get_current_ep_index(self) -> int:
        if self.current_media_kind == MEDIA_KIND_STREAM:
            return 0
        return self.current_index

    def get_current_stream_panel_name(self, limit: int = STREAM_TITLE_PANEL_LIMIT) -> Optional[str]:
        if self.current_media_kind != MEDIA_KIND_STREAM:
            return None
        return truncate_stream_title(self.current_stream_title or self.current_stream_name or "", limit)

    def get_current_ep_name(self) -> Optional[str]:
        if self.current_media_kind == MEDIA_KIND_STREAM:
            return self.current_stream_name
        if not self.episodes or self.current_index >= len(self.episodes):
            return None
        return self.episodes[self.current_index].stem

    def get_time_ms(self) -> int:
        if self.current_media_kind == MEDIA_KIND_STREAM and self.current_stream_source_type == STREAM_SOURCE_SPOTIFY:
            if self._spotify_started_at <= 0:
                return 0
            elapsed = int((time.monotonic() - self._spotify_started_at) * 1000)
            if self._spotify_duration_ms > 0:
                return max(0, min(self._spotify_duration_ms, elapsed))
            return max(0, elapsed)

        with self._vlc_lock:
            if self.player is None:
                return 0
            try:
                return max(0, self.player.get_time())
            except Exception:
                return 0

    def get_length_ms(self) -> int:
        if self.current_media_kind == MEDIA_KIND_STREAM and self.current_stream_source_type == STREAM_SOURCE_SPOTIFY:
            return max(0, self._spotify_duration_ms)

        if self.is_current_youtube_live():
            return 0

        with self._vlc_lock:
            if self.player is None:
                return 0
            try:
                length_ms = max(0, int(self.player.get_length()))
            except Exception:
                length_ms = 0
            if length_ms > 0:
                return length_ms

            if (self.current_media_kind == MEDIA_KIND_STREAM
                    and self.current_stream_source_type == STREAM_SOURCE_YOUTUBE
                    and self._overlay_metadata.get("live_status") != "is_upcoming"):
                # A streaming remux can omit duration even for a finite video.
                try:
                    return max(0, int(float(self._overlay_metadata["duration"]) * 1000))
                except (KeyError, ValueError, TypeError, OverflowError):
                    pass
            return 0

    @staticmethod
    def _normalize_media_location(value: Any) -> str:
        raw = unquote(str(value or "").strip())
        if not raw:
            return ""

        try:
            parsed = urlparse(raw)
        except Exception:
            parsed = None

        if parsed is not None and parsed.scheme.lower() in {"http", "https"}:
            normalized = parsed._replace(
                scheme=parsed.scheme.lower(),
                netloc=parsed.netloc.lower(),
            )
            return urlunparse(normalized)

        if parsed is not None and parsed.scheme.lower() == "file":
            path_text = parsed.path
            if parsed.netloc and parsed.netloc.lower() not in {"", "localhost"}:
                path_text = f"//{parsed.netloc}{path_text}"
            return "file:" + os.path.normcase(os.path.normpath(path_text))

        if parsed is not None and parsed.scheme:
            return raw

        try:
            return "path:" + os.path.normcase(os.path.abspath(os.path.expanduser(raw)))
        except Exception:
            return raw

    def get_actual_ep_index(self) -> int:
        if self.current_media_kind == MEDIA_KIND_STREAM:
            return -1
        if not self.episodes:
            return -1
        if self.player is None:
            return -1

        try:
            media = self.player.get_media()
        except Exception:
            media = None
        if not media:
            return -1

        try:
            current_mrl = self._normalize_media_location(media.get_mrl())
        except Exception:
            return -1
        finally:
            release = getattr(media, "release", None)
            if release is not None:
                release()

        for i, ep in enumerate(self.episodes):
            candidates = [get_episode_playback_mrl(ep), str(ep)]
            try:
                candidates.append(ep.as_uri())
            except Exception:
                pass

            if any(
                self._normalize_media_location(candidate) == current_mrl
                for candidate in candidates
                if candidate
            ):
                return i

        return -1

    def pick_shuffle_show(self) -> Optional[str]:
        shows = get_shows()
        if not shows:
            return None

        choices = [s for s in shows if s != self.shuffle_last]
        if not choices:
            choices = list(shows.keys())

        pick = random.choice(choices)
        self.shuffle_last = pick
        return pick

    def pick_random_episode_in_current_show(self) -> int:
        if not self.episodes:
            return 0
        return random.randint(0, len(self.episodes) - 1)


tv = TVPlayer()


def _introdb_any_segment_enabled() -> bool:
    return any(
        bool(value)
        for value in (
            INTRODB_SKIP_INTROS,
            INTRODB_SKIP_OUTROS,
            INTRODB_SKIP_RECAPS,
            INTRODB_SKIP_PREVIEWS,
        )
    )


def _refresh_introdb_skip_monitor_after_toggle(save: bool = True) -> None:
    """Restart or stop the show auto-skip monitor after a runtime setting changes."""
    try:
        if INTRODB_SKIP_ENABLED and _introdb_any_segment_enabled():
            tv._restart_introdb_skip_monitor()
        else:
            tv._cancel_introdb_skip_monitor()
    except Exception as e:
        log.debug("Could not refresh TheIntroDB skip monitor after toggle: %s", e)

    if save:
        try:
            save_state(tv)
        except Exception:
            pass


def set_introdb_skip_enabled(enabled: bool) -> bool:
    """Legacy master switch for TheIntroDB show auto-skip.

    The UI now controls intro and outro independently, but older callers still
    expect this one switch to turn both of those common skip types on/off.
    """
    global INTRODB_SKIP_ENABLED, INTRODB_SKIP_INTROS, INTRODB_SKIP_OUTROS

    enabled = bool(enabled)
    INTRODB_SKIP_INTROS = enabled
    INTRODB_SKIP_OUTROS = enabled
    INTRODB_SKIP_ENABLED = _introdb_any_segment_enabled()
    _refresh_introdb_skip_monitor_after_toggle()
    return INTRODB_SKIP_ENABLED


def toggle_introdb_skip_enabled() -> bool:
    """Toggle TheIntroDB show auto-skip and return the new master enabled state."""
    return set_introdb_skip_enabled(not bool(INTRODB_SKIP_ENABLED))


def set_introdb_skip_intros(enabled: bool) -> bool:
    """Turn only intro skipping on/off and return the new intro setting."""
    global INTRODB_SKIP_ENABLED, INTRODB_SKIP_INTROS

    INTRODB_SKIP_INTROS = bool(enabled)
    INTRODB_SKIP_ENABLED = _introdb_any_segment_enabled()
    _refresh_introdb_skip_monitor_after_toggle()
    return INTRODB_SKIP_INTROS


def toggle_introdb_skip_intros() -> bool:
    """Toggle only intro skipping and return the new intro setting."""
    return set_introdb_skip_intros(not bool(INTRODB_SKIP_INTROS))


def set_introdb_skip_outros(enabled: bool) -> bool:
    """Turn only outro/credits skipping on/off and return the new outro setting."""
    global INTRODB_SKIP_ENABLED, INTRODB_SKIP_OUTROS

    INTRODB_SKIP_OUTROS = bool(enabled)
    INTRODB_SKIP_ENABLED = _introdb_any_segment_enabled()
    _refresh_introdb_skip_monitor_after_toggle()
    return INTRODB_SKIP_OUTROS


def toggle_introdb_skip_outros() -> bool:
    """Toggle only outro/credits skipping and return the new outro setting."""
    return set_introdb_skip_outros(not bool(INTRODB_SKIP_OUTROS))


def apply_introdb_skip_state(state: dict) -> None:
    """Apply saved IntroDB skip settings without relying on the old master-only flag."""
    global INTRODB_SKIP_ENABLED, INTRODB_SKIP_INTROS, INTRODB_SKIP_OUTROS

    if not isinstance(state, dict):
        return

    if "introdb_skip_intros" in state:
        INTRODB_SKIP_INTROS = bool(state.get("introdb_skip_intros"))
    if "introdb_skip_outros" in state:
        INTRODB_SKIP_OUTROS = bool(state.get("introdb_skip_outros"))

    # Per-segment settings are now the source of truth. The master flag stays
    # enabled only when at least one supported segment type is enabled.
    INTRODB_SKIP_ENABLED = _introdb_any_segment_enabled()
    _refresh_introdb_skip_monitor_after_toggle(save=False)
