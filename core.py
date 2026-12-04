from __future__ import annotations
import asyncio
import json
import logging
import os
import random
import re
import time
import ctypes
import shutil
import subprocess
import sys
import importlib.util
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypeAlias
from urllib.parse import urlparse

import discord
import vlc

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

TV_SHOWS_PATH = r"C:\Shows"
BOT_TOKEN = os.getenv("TV_BOT_TOKEN", "")
GUILD_ID = int(os.getenv("TV_GUILD_ID") or "0")
TV_CHANNEL_ID = int(os.getenv("TV_CHANNEL_ID") or "0")
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".wmv", ".flv", ".webm"}
EPISODES_PER_PAGE = 25
SHOWS_PER_PAGE = 25
STATE_FILE = "tv_state.json"
STREAMS_FILE = "Streams.json"
SUGGESTIONS_FILE = "suggestions.json"
HISTORY_FILE = "watch_history.json"
QUEUE_FILE = "tv_queue.json"
WATCHDOG_INTERVAL = 5
FULLSCREEN_DELAY = 2.5
PANEL_REFRESH_DELAY = 0.5
PROGRESS_BAR_SIZE = 18
SEEK_SECONDS = 15
POSITION_MIN_RESTORE_MS = 5_000
POSITION_END_MARGIN_MS = 10_000
POSITION_SAVE_INTERVAL = 10.0
HISTORY_MAX_DISK = 200
HISTORY_DISPLAY = 10
HISTORY_ITEMS_PER_PAGE = 5
NAV_GUARD_SECONDS = 6
VLC_END_GRACE_SECONDS = 1.0
STREAM_END_IGNORE_SECONDS = 4.0
STREAM_END_MIN_PROGRESS_MS = 3_000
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
USER_STREAMS_CATEGORY = "Submitted Stream"
YTDLP_TIMEOUT_SECONDS = 45
YOUTUBE_MAX_HEIGHT = 1080
YOUTUBE_FALLBACK_HEIGHT = 720
STREAM_TITLE_PANEL_LIMIT = 38
STREAM_LOADING_TITLE = "Loading Stream"
LAST_YTDLP_AUTH_ERROR = ""
LAST_YTDLP_COOKIE_SOURCE = ""
YTDLP_AUTH_NEEDED = False
YTDLP_COOKIES_TXT_CANDIDATES = [
    "cookies.txt",
]
YTDLP_LOGGED_COOKIES_FILE = ""
ARTWORK_NAMES = [
    "poster.jpg", "poster.png", "folder.jpg", "folder.png",
    "banner.jpg", "banner.png", "fanart.jpg", "fanart.png",
    "show.jpg", "show.png",
]
IGNORED_EXTENSIONS = {
    ".srt", ".sub", ".ass", ".ssa", ".vtt", ".idx", ".sup",
    ".pgs", ".usf", ".smi", ".mpl", ".dks",
    ".nfo", ".xml", ".txt", ".jpg", ".jpeg", ".png", ".gif",
    ".tbn", ".webp", ".bmp", ".ico",
    ".db", ".ini", ".sfv", ".md5", ".nzb", ".tmp",
}
TRIGGER_LABELS: Dict[str, str] = {
    "selected": "picked",
    "skipped": "skipped to",
    "prev": "went back to",
    "auto:ended": "auto-played",
    "auto:shuffle": "shuffled to",
    "auto:queue": "from queue",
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


def find_show_art(show_name: str) -> Optional[Path]:
    folder = Path(TV_SHOWS_PATH) / show_name
    for name in ARTWORK_NAMES:
        candidate = folder / name
        if candidate.exists():
            return candidate
    return None


def save_state(player: "TVPlayer") -> None:
    pos_ms = max(0, player.get_time_ms())
    state = {
        "media_kind": player.current_media_kind,
        "show": player.current_show,
        "episode": player.current_index,
        "episode_stem": player.get_current_ep_name() or "",
        "volume": player.get_volume(),
        "shuffle_mode": player.shuffle_mode,
        "position_ms": pos_ms,
        "panel_hidden": PANEL_HIDDEN,
        "stream_category": player.current_stream_category or "",
        "stream_name": player.current_stream_name or "",
        "stream_title": player.current_stream_title or "",
        "stream_uploader": player.current_stream_uploader or "",
        "stream_url": player.current_stream_url or "",
        "stream_original_url": player.current_stream_original_url or "",
        "stream_source_type": player.current_stream_source_type or STREAM_SOURCE_DIRECT,
        "resume_show_name": player.resume_show_name or "",
        "resume_episode_index": max(0, player.resume_episode_index),
        "resume_position_ms": max(0, player.resume_position_ms),
        "resume_shuffle_mode": player.resume_shuffle_mode if player.resume_shuffle_mode in VALID_SHUFFLE_MODES else SHUFFLE_OFF,
    }
    player._last_saved_position_ms = pos_ms
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log.warning("Could not save state: %s", e)


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}

    state: dict = {}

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
        source_type if source_type in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE}
        else STREAM_SOURCE_DIRECT
    )

    resume_show_name = raw.get("resume_show_name", "")
    state["resume_show_name"] = resume_show_name if isinstance(resume_show_name, str) else ""

    resume_episode_index = raw.get("resume_episode_index", 0)
    state["resume_episode_index"] = resume_episode_index if isinstance(resume_episode_index, int) and resume_episode_index >= 0 else 0

    resume_position_ms = raw.get("resume_position_ms", 0)
    state["resume_position_ms"] = resume_position_ms if isinstance(resume_position_ms, int) and resume_position_ms >= 0 else 0

    resume_shuffle_mode = raw.get("resume_shuffle_mode", SHUFFLE_OFF)
    state["resume_shuffle_mode"] = resume_shuffle_mode if resume_shuffle_mode in VALID_SHUFFLE_MODES else SHUFFLE_OFF

    return state


def load_suggestions() -> List[Dict]:
    try:
        with open(SUGGESTIONS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_suggestions(suggestions: List[Dict]) -> None:
    tmp = SUGGESTIONS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(suggestions, f, indent=2)
        os.replace(tmp, SUGGESTIONS_FILE)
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
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_history(history: List[Dict]) -> None:
    tmp = HISTORY_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(history[-HISTORY_MAX_DISK:], f, indent=2)
        os.replace(tmp, HISTORY_FILE)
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


def load_queue() -> None:
    global play_queue
    try:
        with open(QUEUE_FILE, encoding="utf-8") as f:
            data = json.load(f)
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
                if item.get("stream_source_type") == STREAM_SOURCE_YOUTUBE and not item.get("prefetch_status"):
                    item["prefetch_status"] = "pending"
                    changed = True
        if changed:
            save_queue()
        if play_queue:
            log.info("TV queue restored — %d item(s)", len(play_queue))
    except Exception:
        play_queue = []


def save_queue() -> None:
    tmp = QUEUE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(play_queue, f, indent=2)
        os.replace(tmp, QUEUE_FILE)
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
) -> Dict[str, Any]:
    normalized_source_type = str(stream_source_type or "").strip().lower()
    if normalized_source_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE}:
        normalized_source_type = STREAM_SOURCE_YOUTUBE if is_youtube_url(stream_url) else STREAM_SOURCE_DIRECT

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
        "prefetch_status": "pending" if normalized_source_type == STREAM_SOURCE_YOUTUBE else "ready",
    }

    play_queue.append(item)
    save_queue()
    log.info(
        "Stream queued: %s (%s) by %s — queue size: %d",
        stream_name,
        normalized_source_type,
        added_by,
        len(play_queue),
    )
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
                source_label = "YouTube" if source_type == STREAM_SOURCE_YOUTUBE else "Direct Stream"
                stream_category = str(item.get("stream_category") or USER_STREAMS_CATEGORY)
                prefetch_status = str(item.get("prefetch_status") or "").strip().lower()
                status_badge = ""
                if source_type == STREAM_SOURCE_YOUTUBE:
                    if prefetch_status == "ready":
                        status_badge = "  ·  ready"
                    elif prefetch_status in {"pending", "resolving"}:
                        status_badge = "  ·  resolving"
                    elif prefetch_status == "error":
                        status_badge = "  ·  will retry"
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


def collect_episodes(show_folder: Path) -> List[Path]:
    result: List[Path] = []
    warned_exts: set = set()

    def _check(f: Path) -> None:
        ext = f.suffix.lower()
        if ext not in VIDEO_EXTENSIONS and ext not in IGNORED_EXTENSIONS:
            if ext not in warned_exts:
                warned_exts.add(ext)
                log.warning(
                    "Skipping unexpected file type '%s' in '%s' (e.g. '%s')",
                    ext,
                    show_folder.name,
                    f.name,
                )

    root_videos = []
    for item in show_folder.iterdir():
        if item.is_file():
            if item.suffix.lower() in VIDEO_EXTENSIONS:
                root_videos.append(item)
            else:
                _check(item)

    result.extend(sorted(root_videos, key=lambda p: _natural_key(p.name)))

    subfolders = sorted(
        (d for d in show_folder.iterdir() if d.is_dir()),
        key=lambda d: _natural_key(d.name),
    )

    for sub in subfolders:
        sub_videos = []
        for item in sub.rglob("*"):
            if item.is_file():
                if item.suffix.lower() in VIDEO_EXTENSIONS:
                    sub_videos.append(item)
                else:
                    _check(item)
        sub_videos.sort(key=lambda p: _natural_key(str(p.relative_to(sub))))
        result.extend(sub_videos)

    return result


shows_cache: Dict[str, List[Path]] = {}
streams_cache: Dict[str, List[Dict[str, Any]]] = {}


def is_youtube_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
        host = (parsed.netloc or "").lower()
    except Exception:
        return False

    if host.startswith("www."):
        host = host[4:]

    return (
        host in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
        or host.endswith(".youtube.com")
    )


def _normalize_stream_item(item: dict) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict):
        return None

    name = str(item.get("name", "")).strip()
    url = str(item.get("url", "")).strip()
    if not name or not url:
        return None

    source_type = str(item.get("source_type", "")).strip().lower()
    if source_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE}:
        source_type = STREAM_SOURCE_YOUTUBE if is_youtube_url(url) else STREAM_SOURCE_DIRECT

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
        streams_cache = {}
        return

    try:
        with open(stream_file, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        log.warning("Could not load streams file '%s': %s", stream_file, e)
        streams_cache = {}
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


def load_shows_cache() -> None:
    global shows_cache
    base = Path(TV_SHOWS_PATH)

    if not base.exists():
        log.error("TV Shows path not found: %s", TV_SHOWS_PATH)
        shows_cache = {}
        return

    result: Dict[str, List[Path]] = {}
    for folder in sorted(base.iterdir(), key=lambda p: _natural_key(p.name)):
        if folder.is_dir():
            episodes = collect_episodes(folder)
            if episodes:
                result[folder.name] = episodes

    shows_cache = result
    total_eps = sum(len(v) for v in shows_cache.values())
    log.info("Library loaded — %d shows, %d total episodes", len(shows_cache), total_eps)


def get_shows() -> Dict[str, List[Path]]:
    return shows_cache


def library_stats() -> str:
    n_shows = len(shows_cache)
    n_eps = sum(len(v) for v in shows_cache.values())
    n_stream_categories = len(streams_cache)
    n_streams = sum(len(v) for v in streams_cache.values())
    return f"{n_shows} shows · {n_eps} episodes · {n_stream_categories} stream categories · {n_streams} streams"


def get_show_episode_index(show_name: str, episode_path: Path) -> int:
    episodes = shows_cache.get(show_name, [])
    try:
        return episodes.index(episode_path)
    except ValueError:
        return -1


SeasonEntry = Tuple[str, List[Path]]


def get_show_seasons(show_name: str) -> Tuple[List[SeasonEntry], List[Path]]:
    episodes = shows_cache.get(show_name, [])
    show_folder = Path(TV_SHOWS_PATH) / show_name
    root_episodes = [ep for ep in episodes if ep.parent == show_folder]

    try:
        subfolders = sorted(
            (d for d in show_folder.iterdir() if d.is_dir()),
            key=lambda d: _natural_key(d.name),
        )
    except OSError:
        return [], episodes

    seasons: List[SeasonEntry] = []
    for sub in subfolders:
        sub_eps = [ep for ep in episodes if sub in ep.parents]
        if sub_eps:
            seasons.append((sub.name, sub_eps))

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


def _yt_dlp_command_base() -> List[str]:
    remote_args = ["--remote-components", "ejs:npm"]

    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp", *remote_args]

    yt_dlp_exe = shutil.which("yt-dlp")
    if yt_dlp_exe:
        return [yt_dlp_exe, *remote_args]

    raise RuntimeError(
        "yt-dlp is not available. Install it into the same Python that runs the bot, "
        "or make sure the standalone yt-dlp executable is on PATH."
    )


def _is_youtube_signin_error(stderr: str) -> bool:
    value = (stderr or "").lower()
    return "sign in to confirm you're not a bot" in value or "use --cookies-from-browser or --cookies" in value


def get_ytdlp_auth_status() -> Dict[str, str]:
    return {
        "needed": "yes" if YTDLP_AUTH_NEEDED else "no",
        "last_error": LAST_YTDLP_AUTH_ERROR,
        "last_cookie_source": LAST_YTDLP_COOKIE_SOURCE,
    }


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


def _find_cookies_txt_file() -> Optional[str]:
    global YTDLP_LOGGED_COOKIES_FILE

    candidates: List[Path] = []
    script_dir = Path(__file__).resolve().parent
    cwd = Path.cwd()

    for name in YTDLP_COOKIES_TXT_CANDIDATES:
        if not name:
            continue
        p = Path(name)
        if p.is_absolute():
            candidates.append(p)
        else:
            candidates.append(cwd / p)
            candidates.append(script_dir / p)

    seen = set()
    ordered: List[Path] = []
    for p in candidates:
        key = str(p).lower()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(p)

    for p in ordered:
        try:
            if p.is_file():
                resolved = str(p.resolve())
                if YTDLP_LOGGED_COOKIES_FILE != resolved:
                    log.info("yt-dlp will use cookies.txt: %s", resolved)
                    YTDLP_LOGGED_COOKIES_FILE = resolved
                return resolved
        except Exception:
            continue
    return None


def _run_yt_dlp_with_cookie_fallback(
    yt_dlp_args: List[str],
    *,
    require_output: bool = True,
    purpose: str = "yt-dlp request",
) -> Tuple[subprocess.CompletedProcess, str]:
    global LAST_YTDLP_AUTH_ERROR, LAST_YTDLP_COOKIE_SOURCE, YTDLP_AUTH_NEEDED

    LAST_YTDLP_AUTH_ERROR = ""
    LAST_YTDLP_COOKIE_SOURCE = ""
    YTDLP_AUTH_NEEDED = False

    cookies_file = _find_cookies_txt_file()
    if not cookies_file:
        raise RuntimeError(
            "cookies.txt was not found next to core.py or in the current working folder. "
            "Put a valid cookies.txt in the bot folder."
        )

    cmd = _yt_dlp_command_base() + ["--cookies", cookies_file] + yt_dlp_args

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=YTDLP_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{purpose} timed out while using cookies.txt: {cookies_file}") from e
    except Exception as e:
        raise RuntimeError(f"{purpose} failed to start with cookies.txt: {e}") from e

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()

    if proc.returncode == 0 and (stdout or not require_output):
        LAST_YTDLP_COOKIE_SOURCE = cookies_file
        log.info("yt-dlp %s succeeded using cookies.txt: %s", purpose, cookies_file)
        return proc, cookies_file

    if stderr:
        LAST_YTDLP_AUTH_ERROR = stderr
        YTDLP_AUTH_NEEDED = _is_youtube_signin_error(stderr)
        log.warning("yt-dlp %s failed with cookies.txt: %s", purpose, stderr)
        return proc, cookies_file

    raise RuntimeError(f"yt-dlp {purpose} failed with cookies.txt: {cookies_file}")


_youtube_metadata_cache: Dict[str, Dict[str, str]] = {}
_queue_prefetch_tasks: Dict[str, asyncio.Task] = {}



def truncate_stream_title(name: str, limit: int = STREAM_TITLE_PANEL_LIMIT) -> str:
    value = str(name or "").strip()
    if not value:
        return "Unknown"
    if len(value) <= limit:
        return value
    return value[:limit].rstrip()


def get_youtube_metadata(url: str) -> Dict[str, str]:
    cached = _youtube_metadata_cache.get(url)
    if cached is not None:
        return dict(cached)

    yt_dlp_args = [
        "--no-warnings",
        "--no-playlist",
        "--dump-single-json",
        url,
    ]

    try:
        proc, _ = _run_yt_dlp_with_cookie_fallback(
            yt_dlp_args,
            require_output=True,
            purpose="metadata lookup",
        )
    except Exception as e:
        log.warning("yt-dlp metadata lookup failed to start: %s", e)
        return {}

    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0 or not stdout:
        stderr = (proc.stderr or "").strip()
        if stderr:
            log.warning("yt-dlp metadata lookup failed: %s", stderr)
        return {}

    try:
        data = json.loads(stdout)
    except Exception as e:
        log.warning("Could not parse yt-dlp metadata JSON: %s", e)
        return {}

    meta = {
        "title": str(data.get("title") or "").strip(),
        "uploader": str(data.get("uploader") or data.get("channel") or data.get("channel_id") or "").strip(),
    }
    _youtube_metadata_cache[url] = meta
    return dict(meta)


def _run_ytdlp_get_urls(
    url: str,
    *,
    format_selector: str,
    sort_selector: Optional[str] = None,
) -> Tuple[List[str], str]:
    yt_dlp_args = [
        "--no-warnings",
        "--no-playlist",
        "--get-url",
        "--format",
        format_selector,
    ]

    if sort_selector:
        yt_dlp_args += ["--format-sort", sort_selector]

    yt_dlp_args.append(url)

    try:
        proc, _ = _run_yt_dlp_with_cookie_fallback(
            yt_dlp_args,
            require_output=True,
            purpose="stream url resolve",
        )
    except Exception as e:
        raise RuntimeError(str(e)) from e

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()

    if proc.returncode != 0 or not stdout:
        return [], stderr or "No playable URL found"

    lines = [
        line.strip()
        for line in stdout.splitlines()
        if line.strip().startswith(("http://", "https://"))
    ]

    if not lines:
        return [], stderr or "No playable URL found"

    return lines, ""


def resolve_youtube_stream_url(url: str) -> Tuple[str, Optional[str]]:
    # Attempts: from most specific (1080p) to most generic
    attempts = [
        "best",                                   # ultimate fallback
    ]

    last_error = "No playable URL found"

    for fmt in attempts:
        lines, err = _run_ytdlp_get_urls(
            url,
            format_selector=fmt,
            sort_selector=None,      # no custom sort – let yt-dlp decide
        )
        if lines:
            if len(lines) >= 2:
                return lines[0], lines[1]
            return lines[0], None
        if err:
            last_error = err

    raise RuntimeError(last_error)


def resolve_stream_url(url: str, source_type: str = "") -> Tuple[str, str, Optional[str], Dict[str, str]]:
    normalized_type = (source_type or "").strip().lower()
    if normalized_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE}:
        normalized_type = STREAM_SOURCE_YOUTUBE if is_youtube_url(url) else STREAM_SOURCE_DIRECT

    if normalized_type == STREAM_SOURCE_YOUTUBE:
        video_url, audio_url = resolve_youtube_stream_url(url)
        metadata = get_youtube_metadata(url)
        return video_url, STREAM_SOURCE_YOUTUBE, audio_url, metadata

    return url, STREAM_SOURCE_DIRECT, None, {}


def _get_queue_item_by_id(queue_id: str) -> Optional[Dict[str, Any]]:
    for item in play_queue:
        if isinstance(item, dict) and str(item.get("queue_id") or "") == queue_id:
            return item
    return None


def _consume_prefetched_stream_data(item: Dict[str, Any]) -> Optional[Tuple[str, str, Optional[str], Dict[str, str]]]:
    resolved_url = str(item.get("resolved_stream_url") or "").strip()
    if not resolved_url:
        return None

    resolved_source_type = str(item.get("resolved_stream_source_type") or item.get("stream_source_type") or STREAM_SOURCE_DIRECT).strip().lower()
    resolved_audio_url = str(item.get("resolved_audio_url") or "").strip() or None
    metadata = item.get("resolved_stream_metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    return resolved_url, resolved_source_type, resolved_audio_url, dict(metadata)


def _apply_prefetched_stream_result(queue_id: str, resolved: Tuple[str, str, Optional[str], Dict[str, str]]) -> bool:
    item = _get_queue_item_by_id(queue_id)
    if item is None:
        return False

    resolved_url, resolved_source_type, resolved_audio_url, metadata = resolved
    item["resolved_stream_url"] = resolved_url
    item["resolved_stream_source_type"] = resolved_source_type
    if resolved_audio_url:
        item["resolved_audio_url"] = resolved_audio_url
    else:
        item.pop("resolved_audio_url", None)
    item["resolved_stream_metadata"] = dict(metadata or {})
    item["prefetch_status"] = "ready"

    title = str((metadata or {}).get("title") or "").strip()
    uploader = str((metadata or {}).get("uploader") or "").strip()
    if title:
        item["stream_name"] = title[:100]
    if uploader:
        item["stream_category"] = uploader[:100]

    save_queue()
    return True


def _apply_prefetch_error(queue_id: str, error_text: str) -> bool:
    item = _get_queue_item_by_id(queue_id)
    if item is None:
        return False

    item["prefetch_status"] = "error"
    item["prefetch_error"] = str(error_text or "Unknown yt-dlp error")[:500]
    save_queue()
    return True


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
        resolved = await asyncio.to_thread(resolve_stream_url, original_url, source_type)
    except Exception as e:
        log.warning("[Queue Prefetch] Failed for %s: %s", original_url, e)
        _apply_prefetch_error(queue_id, str(e))
        return
    finally:
        _queue_prefetch_tasks.pop(queue_id, None)

    if _apply_prefetched_stream_result(queue_id, resolved):
        log.info("[Queue Prefetch] Ready: %s", original_url)


def schedule_queue_stream_prefetch(item: Optional[Dict[str, Any]]) -> None:
    if not isinstance(item, dict):
        return

    queue_id = str(item.get("queue_id") or "").strip()
    source_type = str(item.get("stream_source_type") or "").strip().lower()
    if not queue_id or source_type != STREAM_SOURCE_YOUTUBE:
        return
    if _consume_prefetched_stream_data(item) is not None:
        item["prefetch_status"] = "ready"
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

    task = loop.create_task(_prefetch_queued_stream(queue_id))
    _queue_prefetch_tasks[queue_id] = task


def schedule_prefetch_for_existing_queue() -> None:
    for item in play_queue:
        if isinstance(item, dict) and item.get("media_kind") == MEDIA_KIND_STREAM:
            schedule_queue_stream_prefetch(item)


player_lock = asyncio.Lock()


class TVPlayer:
    def __init__(self) -> None:
        self.instance: Optional[vlc.Instance] = None
        self.player = None
        self.list_player = None
        self.current_show: Optional[str] = None
        self.current_media_kind: str = MEDIA_KIND_SHOW
        self.current_stream_category: Optional[str] = None
        self.current_stream_name: Optional[str] = None
        self.current_stream_title: Optional[str] = None
        self.current_stream_uploader: Optional[str] = None
        self.current_stream_url: Optional[str] = None
        self.current_stream_original_url: Optional[str] = None
        self.current_stream_source_type: str = STREAM_SOURCE_DIRECT
        self.resume_show_name: Optional[str] = None
        self.resume_episode_index: int = 0
        self.resume_position_ms: int = 0
        self.resume_shuffle_mode: str = SHUFFLE_OFF
        self.episodes: List[Path] = []
        self.current_index: int = 0
        self.shuffle_mode: str = SHUFFLE_OFF
        self.shuffle_last: Optional[str] = None
        self.last_error: Optional[str] = None
        self._fullscreen_task: Optional[asyncio.Task] = None
        self._last_nav_time: float = 0.0
        self._last_saved_position_ms: int = -1
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._vlc_advanced: bool = False
        self._last_pos_save_time: float = 0.0
        self._last_playing_evt_time: float = 0.0
        self._started_playback: bool = False
        self._restore_task: Optional[asyncio.Task] = None
        self._stream_started_at: float = 0.0
        self._ignore_stream_end_until: float = 0.0
        self._recreate_player(stream_mode=False)

    def _capture_resume_from_current_show(self) -> None:
        if self.current_media_kind != MEDIA_KIND_SHOW:
            return
        if not self.current_show:
            return
        if not self.episodes:
            return

        self.resume_show_name = self.current_show
        self.resume_episode_index = max(0, self.current_index)

        try:
            pos_ms = self.get_time_ms()
        except Exception:
            pos_ms = 0

        self.resume_position_ms = max(0, pos_ms)
        self.resume_shuffle_mode = self.shuffle_mode if self.shuffle_mode in VALID_SHUFFLE_MODES else SHUFFLE_OFF

    def _clear_resume_state(self) -> None:
        self.resume_show_name = None
        self.resume_episode_index = 0
        self.resume_position_ms = 0
        self.resume_shuffle_mode = SHUFFLE_OFF

    async def _resume_previous_local_video(self) -> bool:
        show_name = self.resume_show_name
        if not show_name:
            return False

        shows = get_shows()
        if show_name not in shows:
            log.warning("[Resume] Saved show '%s' is no longer in the library", show_name)
            self._clear_resume_state()
            save_state(self)
            return False

        episodes = shows[show_name]
        if not episodes:
            log.warning("[Resume] Saved show '%s' has no episodes", show_name)
            self._clear_resume_state()
            save_state(self)
            return False

        ep_index = max(0, min(self.resume_episode_index, len(episodes) - 1))
        pos_ms = max(0, self.resume_position_ms)
        shuffle_mode = self.resume_shuffle_mode if self.resume_shuffle_mode in VALID_SHUFFLE_MODES else SHUFFLE_OFF

        log.info(
            "[Resume] Returning from ended YouTube video to %s ep %d at %s",
            show_name,
            ep_index + 1,
            format_ms(pos_ms),
        )

        async with player_lock:
            self.shuffle_mode = shuffle_mode
            self.load_show(show_name, episodes, start_index=ep_index)
            if pos_ms > 0:
                self.restore_position(pos_ms)

        log_history(show_name, episodes[ep_index].stem, ep_index, "restore", user="Auto")
        self._clear_resume_state()
        self._stream_started_at = 0.0
        self._ignore_stream_end_until = 0.0
        save_state(self)
        return True

    def _build_instance(self, stream_mode: bool = False) -> vlc.Instance:
        options = [
            "--quiet",
            "--verbose=-1",
            "--file-caching=3000",
            "--network-caching=5000",
            "--disc-caching=3000",
            "--live-caching=5000",
            "--no-sub-autodetect-file",
            "--no-spu",
            "--avcodec-hw=none",
            "--no-video-title-show",
            "--no-snapshot-preview",
        ]

        if stream_mode:
            options.extend([
                "--network-caching=8000",
                "--live-caching=8000",
                "--clock-jitter=0",
                "--clock-synchro=0",
                "--drop-late-frames",
                "--skip-frames",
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

    def _recreate_player(self, stream_mode: bool = False) -> None:
        volume = 70
        try:
            if self.player is not None:
                current_volume = self.player.audio_get_volume()
                if current_volume >= 0:
                    volume = current_volume
        except Exception:
            pass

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

        self.instance = self._build_instance(stream_mode=stream_mode)
        self.player = self.instance.media_player_new()
        self.list_player = self.instance.media_list_player_new()
        self.list_player.set_media_player(self.player)
        self._wire_vlc_events()

        try:
            self.player.audio_set_volume(volume)
        except Exception:
            pass

    def _dispatch(self, coro) -> None:
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _on_vlc_next_item(self, event) -> None:
        self._vlc_advanced = True
        self._dispatch(self._handle_auto_advance())

    def _on_vlc_end_reached(self, event) -> None:
        self._dispatch(self._handle_end_reached())

    def _on_vlc_error(self, event) -> None:
        self._dispatch(self._handle_error())

    def _on_vlc_length_changed(self, event) -> None:
        self._dispatch(_update_panel_safe())

    def _on_vlc_time_changed(self, event) -> None:
        if time.monotonic() - self._last_pos_save_time >= POSITION_SAVE_INTERVAL:
            self._dispatch(self._handle_time_changed())

    def _on_vlc_paused(self, event) -> None:
        self._dispatch(_update_panel_safe())

    def _on_vlc_playing(self, event) -> None:
        self._started_playback = True
        now = time.monotonic()
        if now - self._last_playing_evt_time >= 2.0:
            self._last_playing_evt_time = now
            self._dispatch(_update_panel_safe())

    def _on_vlc_media_changed(self, event) -> None:
        self._dispatch(_update_panel_safe())

    async def _handle_auto_advance(self) -> None:
        if self.nav_guard_active():
            return

        actual_idx = self.get_actual_ep_index()
        if actual_idx < 0 or actual_idx == self.current_index:
            return

        old_idx = self.current_index
        self.current_index = actual_idx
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

    async def _play_queue_item(self, item: Dict[str, Any]) -> bool:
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

            prefetched = _consume_prefetched_stream_data(item)
            if prefetched is None and source_type == STREAM_SOURCE_YOUTUBE:
                queue_id = str(item.get("queue_id") or "").strip()
                if queue_id:
                    task = _queue_prefetch_tasks.get(queue_id)
                    if task is not None and not task.done():
                        try:
                            await task
                        except Exception:
                            pass
                    prefetched = _consume_prefetched_stream_data(item)

            log.info("[Queue] Loading stream: %s (%s)", stream_name, source_type or "auto")

            async with player_lock:
                self.begin_stream_loading(stream_category, stream_name, stream_url, source_type)

            await _update_panel_safe()

            async with player_lock:
                await asyncio.to_thread(self.play_stream, stream_category, stream_name, stream_url, source_type, prefetched)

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
            self.load_show(q_show, episodes, start_index=q_ep)

        log_history(q_show, episodes[q_ep].stem, q_ep, "auto:queue", user=user)
        return True

    async def _play_next_queue_item(self, *, resume_previous: bool = False) -> bool:
        while play_queue:
            next_item = play_queue.pop(0)
            save_queue()

            try:
                played = await self._play_queue_item(next_item)
            except Exception as e:
                log.warning("[Queue] Failed to play queued item: %s", e)
                played = False

            if played:
                return True

        if resume_previous:
            return await self._resume_previous_local_video()

        return False

    async def stop_stream(self) -> bool:
        if self.current_media_kind != MEDIA_KIND_STREAM:
            return False

        try:
            async with player_lock:
                self.player.stop()
        except Exception:
            pass

        self._stream_started_at = 0.0
        self._ignore_stream_end_until = 0.0
        self.last_error = None

        if await self._play_next_queue_item(resume_previous=True):
            channel = await _get_tv_channel_safe()
            await _repost_panel_safe(channel)
            return True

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
        save_state(self)
        return True

    def _should_ignore_stream_end(self) -> bool:
        if self.current_media_kind != MEDIA_KIND_STREAM:
            return False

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

    async def _handle_end_reached(self) -> None:
        await asyncio.sleep(VLC_END_GRACE_SECONDS)

        if self.current_media_kind == MEDIA_KIND_STREAM:
            if self._should_ignore_stream_end():
                await _update_panel_safe()
                return

            if await self._play_next_queue_item(resume_previous=self.current_stream_source_type == STREAM_SOURCE_YOUTUBE):
                channel = await _get_tv_channel_safe()
                await _repost_panel_safe(channel)
                return

            await _update_panel_safe()
            return

        if self._vlc_advanced:
            self._vlc_advanced = False
            return

        if not self.current_show:
            return

        log.info("[VLC Event] End of show: %s", self.current_show)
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

    async def _handle_error(self) -> None:
        ep_name = self.get_current_ep_name() or "unknown file"
        self.last_error = f"VLC error on: {ep_name}"

        log.warning(
            "[VLC Event] Playback error on %s (show=%s, index=%d, started=%s)",
            ep_name,
            self.current_show,
            self.current_index,
            self._started_playback,
        )

        await _update_panel_safe()

    async def _handle_time_changed(self) -> None:
        now = time.monotonic()
        if now - self._last_pos_save_time < POSITION_SAVE_INTERVAL:
            return
        self._last_pos_save_time = now
        if self.get_time_ms() > 0:
            save_state(self)

    def _get_player_hwnd(self) -> Optional[int]:
        if self.player is None:
            return None

        try:
            hwnd = self.player.get_hwnd()
            if hwnd:
                return int(hwnd)
        except Exception:
            pass

        return None

    def _bring_vlc_to_front(self) -> bool:
        hwnd = self._get_player_hwnd()
        if not hwnd:
            return False

        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32

            SW_RESTORE = 9
            HWND_TOPMOST = -1
            HWND_NOTOPMOST = -2
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_SHOWWINDOW = 0x0040

            fg_hwnd = user32.GetForegroundWindow()
            current_thread_id = kernel32.GetCurrentThreadId()
            fg_thread_id = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            target_thread_id = user32.GetWindowThreadProcessId(hwnd, None)

            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)

            attached_fg = False
            attached_target = False

            if fg_thread_id and fg_thread_id != current_thread_id:
                attached_fg = bool(user32.AttachThreadInput(current_thread_id, fg_thread_id, True))
            if target_thread_id and target_thread_id != current_thread_id:
                attached_target = bool(user32.AttachThreadInput(current_thread_id, target_thread_id, True))

            user32.BringWindowToTop(hwnd)
            ok = bool(user32.SetForegroundWindow(hwnd))
            user32.SetFocus(hwnd)
            user32.SetActiveWindow(hwnd)

            if attached_fg:
                user32.AttachThreadInput(current_thread_id, fg_thread_id, False)
            if attached_target:
                user32.AttachThreadInput(current_thread_id, target_thread_id, False)

            return ok or bool(user32.GetForegroundWindow() == hwnd)
        except Exception as e:
            log.warning("Could not bring VLC to front: %s", e)
            return False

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
        if not self.episodes:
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
        self._started_playback = False
        self.current_index = max(0, min(index, len(self.episodes) - 1))
        self._stamp_nav()
        self.list_player.play_item_at_index(self.current_index)
        self._set_fullscreen()
        save_state(self)

    def load_show(self, show_name: str, episodes: List[Path], start_index: int = 0) -> None:
        if not episodes:
            log.warning("load_show: empty list for '%s' — ignoring", show_name)
            return

        if self.current_media_kind == MEDIA_KIND_STREAM:
            self._recreate_player(stream_mode=False)

        self.current_media_kind = MEDIA_KIND_SHOW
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

        try:
            try:
                self.list_player.stop()
            except Exception:
                pass

            media_list = self.instance.media_list_new()
            for ep in episodes:
                media = self.instance.media_new(str(ep))
                media.add_option(":avcodec-hw=none")
                media.add_option(":no-avcodec-dr")
                media.add_option(":no-spu")
                media.add_option(":no-sub-autodetect-file")
                media_list.add_media(media)

            self.list_player.set_media_list(media_list)
            self.current_show = show_name
            self.episodes = episodes
            self.current_index = max(0, min(start_index, len(episodes) - 1))
            self._stamp_nav()
            self.list_player.play_item_at_index(self.current_index)
            self._set_fullscreen()

            log.info(
                "Playing: %s — ep %d/%d",
                show_name,
                self.current_index + 1,
                len(episodes),
            )
            save_state(self)

        except Exception as e:
            self.last_error = str(e)
            log.error("load_show failed: %s", e)

    def begin_stream_loading(
        self,
        category: str,
        stream_name: str,
        stream_url: str,
        source_type: str = "",
    ) -> None:
        if self.current_media_kind == MEDIA_KIND_SHOW:
            self._capture_resume_from_current_show()

        display_category = str(category or USER_STREAMS_CATEGORY).strip() or USER_STREAMS_CATEGORY
        display_name = str(stream_name or STREAM_LOADING_TITLE).strip() or STREAM_LOADING_TITLE
        normalized_source_type = str(source_type or "").strip().lower()
        if normalized_source_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE}:
            normalized_source_type = STREAM_SOURCE_YOUTUBE if is_youtube_url(stream_url) else STREAM_SOURCE_DIRECT

        self.current_media_kind = MEDIA_KIND_STREAM
        self.current_show = f"Stream · {STREAM_LOADING_TITLE}"
        self.current_stream_category = display_category
        self.current_stream_name = STREAM_LOADING_TITLE
        self.current_stream_title = STREAM_LOADING_TITLE
        self.current_stream_uploader = display_category
        self.current_stream_url = None
        self.current_stream_original_url = stream_url
        self.current_stream_source_type = normalized_source_type
        self.last_error = None
        self._vlc_advanced = False
        self._started_playback = False
        self._stream_started_at = 0.0
        self._ignore_stream_end_until = 0.0
        self.episodes = []
        self.current_index = 0
        self._stamp_nav()
        save_state(self)

    def play_stream(
        self,
        category: str,
        stream_name: str,
        stream_url: str,
        source_type: str = "",
        prefetched: Optional[Tuple[str, str, Optional[str], Dict[str, str]]] = None,
    ) -> None:
        if self.current_media_kind == MEDIA_KIND_SHOW:
            self._capture_resume_from_current_show()
        self.last_error = None
        self._vlc_advanced = False
        self._started_playback = False

        try:
            if prefetched is not None:
                resolved_url, resolved_source_type, resolved_audio_url, stream_metadata = prefetched
            else:
                resolved_url, resolved_source_type, resolved_audio_url, stream_metadata = resolve_stream_url(stream_url, source_type)

            self._recreate_player(stream_mode=True)

            media = self.instance.media_new(resolved_url)
            media.add_option(":input-repeat=0")
            media.add_option(":network-caching=8000")
            media.add_option(":live-caching=8000")
            media.add_option(":file-caching=3000")
            media.add_option(":avcodec-hw=none")
            media.add_option(":no-avcodec-dr")
            media.add_option(":no-spu")
            media.add_option(":no-sub-autodetect-file")
            media.add_option(":clock-jitter=0")
            media.add_option(":clock-synchro=0")

            if resolved_audio_url:
                media.add_option(f":input-slave={resolved_audio_url}")

            self.player.set_media(media)
            self.current_media_kind = MEDIA_KIND_STREAM
            youtube_title = str(stream_metadata.get("title") or "").strip()
            youtube_uploader = str(stream_metadata.get("uploader") or "").strip()
            display_title = youtube_title or stream_name

            self.current_stream_category = youtube_uploader or category
            self.current_show = f"Stream · {self.current_stream_category}"
            self.current_stream_name = display_title
            self.current_stream_title = display_title
            self.current_stream_uploader = youtube_uploader or category
            self.current_stream_url = resolved_url
            self.current_stream_original_url = stream_url
            self.current_stream_source_type = resolved_source_type
            self._stream_started_at = time.monotonic()
            self._ignore_stream_end_until = self._stream_started_at + STREAM_END_IGNORE_SECONDS
            self.episodes = []
            self.current_index = 0
            self._stamp_nav()
            self.player.play()
            self._set_fullscreen()

            log.info(
                "Playing stream: %s / %s (%s%s)",
                self.current_stream_category,
                self.current_stream_name,
                resolved_source_type,
                " + separate audio" if resolved_audio_url else "",
            )
            save_state(self)
        except Exception as e:
            self.last_error = str(e)
            restore_like_startup = _startup_restore_matches_saved_stream(category, stream_name, stream_url, source_type)
            if restore_like_startup:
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
                log.warning("play_stream restore skipped during startup: %s", e)
                return
            log.error("play_stream failed: %s", e)
            raise

    def restore_position(self, position_ms: int) -> None:
        if self.current_media_kind == MEDIA_KIND_STREAM:
            return
        if position_ms < POSITION_MIN_RESTORE_MS:
            return

        if self._restore_task and not self._restore_task.done():
            self._restore_task.cancel()

        async def _do() -> None:
            for _ in range(16):
                await asyncio.sleep(0.5)
                if not self._started_playback:
                    continue
                dur = self.player.get_length()
                if dur > 0:
                    if position_ms < dur - POSITION_END_MARGIN_MS:
                        self.player.set_time(position_ms)
                        log.info("Restored position: %s", format_ms(position_ms))
                    else:
                        log.info("Saved position near end — starting from beginning")
                    return
            log.warning("Could not restore position — no duration reported")

        self._restore_task = asyncio.create_task(_do())

    def next_episode(self) -> None:
        if self.current_media_kind == MEDIA_KIND_STREAM:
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
        if self.current_index > 0:
            self.play_index(self.current_index - 1)

    def toggle_pause(self) -> None:
        self.player.pause()
        save_state(self)

    def seek_relative(self, seconds: int) -> None:
        cur = self.player.get_time()
        dur = self.player.get_length()
        if cur < 0 or dur <= 0:
            return
        self.player.set_time(max(0, min(dur - 1000, cur + seconds * 1000)))

    def set_volume(self, pct: int) -> None:
        clamped = max(0, min(100, pct))
        if clamped != self.get_volume():
            self.player.audio_set_volume(clamped)
            save_state(self)

    def get_volume(self) -> int:
        vol = self.player.audio_get_volume()
        return vol if vol >= 0 else 70

    def get_state(self):
        return self.list_player.get_state()

    def is_paused(self) -> bool:
        return self.player.get_state() == vlc.State.Paused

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
        return self.player.get_time()

    def get_length_ms(self) -> int:
        return self.player.get_length()

    def get_actual_ep_index(self) -> int:
        if self.current_media_kind == MEDIA_KIND_STREAM:
            return -1
        if not self.episodes:
            return -1

        media = self.player.get_media()
        if not media:
            return -1

        try:
            mrl = media.get_mrl()
            for i, ep in enumerate(self.episodes):
                if ep.as_uri() == mrl:
                    return i
        except Exception:
            pass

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