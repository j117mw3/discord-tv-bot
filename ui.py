from __future__ import annotations
import asyncio
import random
import re
import time
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

import discord
from discord.ui import Button, Select, View

import core
import stremio_accounts
import online_catalog
from yt import yt as yt_tools
from sptfy import sptfy_core as spotify_tools

get_tv_channel: Optional[Callable] = None
repost_panel: Optional[Callable] = None
update_panel: Optional[Callable] = None
is_current_panel_message: Optional[Callable[[int], bool]] = None
STREAM_SKIP_IN_PROGRESS = False
STREAM_START_IN_PROGRESS = False
_STREAM_SUBMIT_LOCK: Optional[asyncio.Lock] = None
STREAM_EPHEMERAL_TIMEOUT_SECONDS = 60.0
STREAM_HISTORY_REPLAY_DELETE_SECONDS = 2.0
# Interactive browser popups should stay usable long enough for big NAS libraries.
# Short auto-delete timers caused Discord 10008/10062 errors while users were still picking shows.
BROWSER_VIEW_TIMEOUT_SECONDS = 900.0


async def ensure_live_panel(inter: discord.Interaction) -> bool:
    if is_current_panel_message is None:
        return True

    msg = inter.message
    if msg is None:
        return True

    if is_current_panel_message(msg.id):
        return True

    notice = "That panel is old. Use the current panel at the bottom of the channel."

    try:
        if inter.response.is_done():
            msg = await inter.followup.send(notice, ephemeral=True, wait=True)
            asyncio.create_task(_delete_message_later(msg))
        else:
            await inter.response.send_message(notice, ephemeral=True)
            asyncio.create_task(_delete_interaction_response_later(inter))
    except discord.HTTPException:
        pass

    return False


MODE_LABELS = {
    core.SHUFFLE_OFF: "Normal",
    core.SHUFFLE_EPISODES: "Shuffle Episodes",
    core.SHUFFLE_SHOWS: "Random",
}

GF2_REPLAY_LABELS = {
    core.gf2_media.REPLAY_OFF: "Off",
    core.gf2_media.REPLAY_ONCE: "Replay once",
    core.gf2_media.REPLAY_LOOP: "Loop",
}

COLOR_BROWSE = 0x5865F2
COLOR_QUEUE = 0x57F287
COLOR_PAUSED = 0xF0A500
COLOR_ERROR = 0xE74C3C
COLOR_INFO = 0x2B2D31


def _stream_source_label(source_type: str) -> str:
    value = str(source_type or "").strip().lower()
    if value == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify"):
        return "Spotify"
    if value == getattr(core, "STREAM_SOURCE_YOUTUBE", "youtube"):
        return "YouTube"
    return "Direct Stream"


def _stream_source_badge(source_type: str) -> str:
    value = str(source_type or "").strip().lower()
    if value == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify"):
        return "  🎵 Spotify"
    if value == getattr(core, "STREAM_SOURCE_YOUTUBE", "youtube"):
        return "  🎬 YouTube"
    return "  📡 Stream"


def _get_stream_submit_lock() -> asyncio.Lock:
    global _STREAM_SUBMIT_LOCK
    if _STREAM_SUBMIT_LOCK is None:
        _STREAM_SUBMIT_LOCK = asyncio.Lock()
    return _STREAM_SUBMIT_LOCK


def _is_stream_or_show_busy() -> bool:
    if STREAM_START_IN_PROGRESS:
        return True

    tv = getattr(core, "tv", None)
    if tv is None:
        return False

    if bool(getattr(tv, "current_show", None)):
        return True

    if getattr(tv, "current_media_kind", None) == getattr(core, "MEDIA_KIND_STREAM", "stream"):
        if bool(getattr(tv, "current_stream_name", None)):
            return True
        if bool(getattr(tv, "current_stream_title", None)):
            return True
        if bool(getattr(tv, "current_stream_original_url", None)):
            return True

    return False


def _is_stream_busy() -> bool:
    if STREAM_START_IN_PROGRESS:
        return True

    tv = getattr(core, "tv", None)
    if tv is None:
        return False

    if tv.rumble_loading or tv._restoring_interrupted_show:
        return True

    if getattr(tv, "current_media_kind", None) != getattr(core, "MEDIA_KIND_STREAM", "stream"):
        return False

    return any(
        bool(getattr(tv, attr, None))
        for attr in (
            "current_stream_name",
            "current_stream_title",
            "current_stream_original_url",
            "current_stream_url",
        )
    )


async def _reserve_stream_start(force_queue: bool = False) -> tuple[bool, bool]:
    global STREAM_START_IN_PROGRESS

    async with _get_stream_submit_lock():
        if force_queue or _is_stream_busy():
            return False, False

        STREAM_START_IN_PROGRESS = True
        return True, True


async def _release_stream_start_reservation() -> None:
    global STREAM_START_IN_PROGRESS

    async with _get_stream_submit_lock():
        STREAM_START_IN_PROGRESS = False


def _queue_stream_for_later(
    stream_name: str,
    stream_url: str,
    user_name: str,
    stream_category: str,
    source_type: str,
    *,
    gf2_replay: Optional[str] = None,
) -> Any:
    queued_item = core.add_stream_to_queue(
        stream_name,
        stream_url,
        user_name,
        stream_category,
        source_type,
        extra_fields={"gf2_replay": gf2_replay} if gf2_replay is not None else None,
    )

    if queued_item is None and getattr(core, "play_queue", None):
        try:
            queued_item = core.play_queue[-1]
        except Exception:
            queued_item = None

    prefetch = getattr(core, "schedule_queue_stream_prefetch", None)
    if callable(prefetch) and queued_item is not None:
        try:
            prefetch(queued_item)
        except Exception as e:
            try:
                core.log.warning("Could not prefetch queued stream: %s", e)
            except Exception:
                pass

    return queued_item


def _move_queued_items_to_next(items: List[Any]) -> int:
    """Move newly queued stream item(s) to the front of the future queue.

    The currently playing stream is not stored in core.play_queue, so index 0 is
    the next thing that will play after the current stream ends. This preserves
    the order of playlist/album chunks while putting them ahead of older queued
    items.
    """
    queue = getattr(core, "play_queue", None)
    if not isinstance(queue, list) or not items:
        return 0

    wanted_ids: list[str] = []
    wanted_objects: list[Any] = []

    for item in items:
        if not isinstance(item, dict):
            continue
        queue_id = str(item.get("queue_id") or "").strip()
        if queue_id and queue_id not in wanted_ids:
            wanted_ids.append(queue_id)
        else:
            wanted_objects.append(item)

    if not wanted_ids and not wanted_objects:
        return 0

    wanted_id_set = set(wanted_ids)
    moved: list[Any] = []
    remaining: list[Any] = []

    for queued_item in queue:
        queued_id = ""
        if isinstance(queued_item, dict):
            queued_id = str(queued_item.get("queue_id") or "").strip()

        if queued_id and queued_id in wanted_id_set:
            moved.append(queued_item)
            continue

        if any(queued_item is wanted for wanted in wanted_objects):
            moved.append(queued_item)
            continue

        remaining.append(queued_item)

    if not moved:
        return 0

    queue[:] = moved + remaining

    save_queue = getattr(core, "save_queue", None)
    if callable(save_queue):
        try:
            save_queue()
        except Exception as e:
            try:
                core.log.warning("Could not save queue after Play next reorder: %s", e)
            except Exception:
                pass

    return len(moved)


def _playlist_entry_name(entry: dict[str, str], fallback: str = "YouTube Stream") -> str:
    value = str(entry.get("title") or "").strip()
    if value:
        return value[:100]
    index = str(entry.get("index") or "").strip()
    if index:
        return f"Playlist Video {index}"
    return fallback


def _playlist_entry_category(entry: dict[str, str], fallback: str = core.USER_STREAMS_CATEGORY) -> str:
    return (
        str(entry.get("uploader") or "").strip()
        or str(entry.get("playlist_title") or "").strip()
        or str(fallback or core.USER_STREAMS_CATEGORY).strip()
        or core.USER_STREAMS_CATEGORY
    )[:100]


def _playlist_entry_total(entry: dict[str, str], fallback: int = 0) -> int:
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


def _playlist_total_from_items(items: list[dict[str, str]]) -> int:
    for item in items:
        if isinstance(item, dict):
            total = _playlist_entry_total(item)
            if total > 0:
                return total
    return 0


def _playlist_total_label(total: int) -> str:
    if total <= 0:
        return "unknown playlist size"
    if total == 1:
        return "1 video"
    return f"{total} videos"


def _playlist_entry_playback_metadata(entry: dict[str, str]) -> dict[str, str]:
    """Metadata from flat playlist lookup so playback does not need a second yt-dlp metadata call."""
    if not isinstance(entry, dict):
        return {}

    metadata: dict[str, str] = {}
    for source_key, target_key in (
        ("title", "title"),
        ("uploader", "uploader"),
        ("channel", "uploader"),
        ("playlist_title", "playlist_title"),
        ("id", "id"),
        ("video_id", "id"),
        ("url", "webpage_url"),
        ("webpage_url", "webpage_url"),
    ):
        value = str(entry.get(source_key) or "").strip()
        if value and target_key not in metadata:
            metadata[target_key] = value[:500]
    return metadata


def _fallback_youtube_playlist_name(url: str) -> str:
    safe = str(url or "").strip().rstrip("/")
    if safe:
        safe = safe.replace("https://", "").replace("http://", "")
        safe = safe.split("?")[0].strip("/") or safe
        safe = safe[:60].strip()
    return safe or f"Untitled Playlist {time.strftime('%Y%m%d-%H%M%S')}"


def _youtube_playlist_name_from_items(playlist_items: list[dict[str, str]], url: str) -> str:
    for item in playlist_items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("playlist_title") or "").strip()
        if title and title.lower() not in {"youtube playlist", "playlist"}:
            return title[:100]
    return _fallback_youtube_playlist_name(url)[:100]


def _youtube_playlist_save_note(saved: Optional[bool]) -> str:
    if saved is True:
        return "\nSaved to **YT-Playlists**."
    if saved is False:
        return "\nPlaylist already saved in **YT-Playlists**."
    return ""


async def _get_youtube_playlist_items_if_needed(
    url: str,
    source_type: str,
    *,
    max_items: int | None = None,
    start_index: int = 1,
) -> list[dict[str, str]]:
    if source_type != getattr(core, "STREAM_SOURCE_YOUTUBE", "youtube"):
        return []

    checker = getattr(core, "is_youtube_playlist_url", None)
    if callable(checker):
        try:
            if not checker(url):
                return []
        except Exception:
            return []

    getter = getattr(core, "get_youtube_playlist_items", None)
    if not callable(getter):
        return []

    safe_max = int(max_items or getattr(core, "YOUTUBE_PLAYLIST_INITIAL_WINDOW", 3))

    try:
        items = await asyncio.to_thread(
            getter,
            url,
            max_items=safe_max,
            start_index=max(1, int(start_index or 1)),
        )
    except Exception as e:
        try:
            core.log.warning("Could not load YouTube playlist window: %s", e)
        except Exception:
            pass
        return []

    return [item for item in items if isinstance(item, dict) and str(item.get("url") or "").strip()]


def _queue_youtube_playlist_items(
    playlist_items: list[dict[str, str]],
    *,
    added_by: str,
    stream_category: str,
    start_index: int,
    playlist_url: str = "",
    auto_prefetch: bool = False,
) -> list[Any]:
    queue_fn = getattr(core, "queue_youtube_playlist_items", None)
    if callable(queue_fn):
        return queue_fn(
            playlist_items,
            added_by=added_by,
            stream_category=stream_category,
            start_index=start_index,
            playlist_url=playlist_url,
            auto_prefetch=auto_prefetch,
        )

    queued: list[Any] = []
    for item in playlist_items[max(0, start_index):]:
        queued.append(
            _queue_stream_for_later(
                _playlist_entry_name(item),
                str(item.get("url") or "").strip(),
                added_by,
                _playlist_entry_category(item, stream_category),
                core.STREAM_SOURCE_YOUTUBE,
            )
        )
    return queued


def _schedule_youtube_playlist_prefetch_window(playlist_url: str) -> None:
    """Disabled on purpose.

    The first playlist version scheduled a delayed YouTube playable-URL prefetch
    after the first video started. That hidden yt-dlp call is what caused
    bot/cookie checks. Future YouTube videos now resolve only when they are
    actually selected for playback.
    """
    return


def _spotify_entry_name(entry: dict[str, Any], fallback: str = "Spotify Track") -> str:
    value = str(entry.get("display_title") or entry.get("title") or "").strip()
    if value:
        return value[:100]
    index = str(entry.get("index") or "").strip()
    if index:
        return f"Spotify Track {index}"
    return fallback


def _spotify_entry_category(entry: dict[str, Any], fallback: str = core.USER_STREAMS_CATEGORY) -> str:
    return (
        str(entry.get("artists") or "").strip()
        or str(entry.get("spotify_collection_name") or "").strip()
        or str(fallback or core.USER_STREAMS_CATEGORY).strip()
        or core.USER_STREAMS_CATEGORY
    )[:100]


def _spotify_collection_total_from_items(items: list[dict[str, Any]]) -> int:
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("spotify_collection_total", "total_tracks", "total", "playlist_total"):
            try:
                value = int(str(item.get(key) or "").strip())
            except Exception:
                continue
            if value > 0:
                return value
    return 0


def _spotify_collection_type_from_items(items: list[dict[str, Any]]) -> str:
    for item in items:
        if isinstance(item, dict):
            value = str(item.get("spotify_collection_type") or "").strip().lower()
            if value in {"playlist", "album"}:
                return value
    return "playlist"


def _spotify_collection_name_from_items(items: list[dict[str, Any]], fallback: str = "Spotify Collection") -> str:
    for item in items:
        if isinstance(item, dict):
            value = str(item.get("spotify_collection_name") or "").strip()
            if value:
                return value[:100]
    return fallback


def _spotify_collection_total_label(total: int, collection_type: str = "playlist") -> str:
    noun = "track"
    if total <= 0:
        return "unknown collection size"
    if total == 1:
        return "1 track"
    return f"{total} {noun}s"


def _spotify_collection_title(collection_type: str, queued: bool) -> str:
    label = "Album" if collection_type == "album" else "Playlist"
    return f"📑  Spotify {label} Queued" if queued else f"📡  Loading Spotify {label}"


async def _get_spotify_collection_items_if_needed(
    url: str,
    source_type: str,
    *,
    max_items: int | None = None,
    start_index: int = 1,
) -> list[dict[str, Any]]:
    if source_type != getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify"):
        return []

    checker = getattr(core, "is_spotify_collection_url", None)
    if callable(checker):
        try:
            if not checker(url):
                return []
        except Exception:
            return []

    getter = getattr(core, "get_spotify_collection_items", None)
    if not callable(getter):
        return []

    safe_max = int(max_items or getattr(core, "SPOTIFY_COLLECTION_INITIAL_WINDOW", 3))

    try:
        items = await asyncio.to_thread(
            getter,
            url,
            max_items=safe_max,
            start_index=max(1, int(start_index or 1)),
        )
    except Exception as e:
        try:
            core.log.warning("Could not load Spotify playlist/album window: %s", e)
        except Exception:
            pass
        return []

    return [item for item in items if isinstance(item, dict) and str(item.get("url") or item.get("open_url") or "").strip()]


def _queue_spotify_collection_items(
    collection_items: list[dict[str, Any]],
    *,
    added_by: str,
    stream_category: str,
    start_index: int,
    collection_url: str = "",
) -> list[Any]:
    queue_fn = getattr(core, "queue_spotify_collection_items", None)
    if callable(queue_fn):
        return queue_fn(
            collection_items,
            added_by=added_by,
            stream_category=stream_category,
            start_index=start_index,
            collection_url=collection_url,
        )

    queued: list[Any] = []
    for item in collection_items[max(0, start_index):]:
        queued.append(
            _queue_stream_for_later(
                _spotify_entry_name(item),
                str(item.get("url") or item.get("open_url") or "").strip(),
                added_by,
                _spotify_entry_category(item, stream_category),
                core.STREAM_SOURCE_SPOTIFY,
            )
        )
    return queued


def _interaction_is_current_main_panel(inter: discord.Interaction) -> bool:
    if is_current_panel_message is None:
        return False

    msg = getattr(inter, "message", None)
    if msg is None:
        return False

    try:
        return bool(is_current_panel_message(msg.id))
    except Exception:
        return False


async def _delete_original_response_later(
    inter: discord.Interaction,
    delay: float = STREAM_EPHEMERAL_TIMEOUT_SECONDS,
) -> None:
    if _interaction_is_current_main_panel(inter):
        return

    await asyncio.sleep(delay)

    if _interaction_is_current_main_panel(inter):
        return

    try:
        await inter.delete_original_response()
    except Exception:
        pass


async def _delete_message_later(
    message: Any,
    delay: float = STREAM_EPHEMERAL_TIMEOUT_SECONDS,
) -> None:
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception:
        pass


async def _delete_interaction_response_later(
    inter: discord.Interaction,
    delay: float = STREAM_EPHEMERAL_TIMEOUT_SECONDS,
) -> None:
    await asyncio.sleep(delay)
    try:
        await inter.delete_original_response()
    except Exception:
        pass


async def _delete_source_message_later(
    inter: discord.Interaction,
    delay: float = 0.15,
    source_message: Any = None,
) -> None:
    await asyncio.sleep(delay)
    msg = source_message or getattr(inter, "message", None)
    if msg is None:
        return
    try:
        if is_current_panel_message is not None and is_current_panel_message(msg.id):
            return
    except Exception:
        pass
    try:
        await msg.delete()
    except Exception:
        pass


async def _send_self_deleting_ephemeral(
    inter: discord.Interaction,
    *,
    content: Optional[str] = None,
    embed: Optional[discord.Embed] = None,
    view: Optional[View] = None,
    delete_after: float = STREAM_EPHEMERAL_TIMEOUT_SECONDS,
) -> None:
    if inter.response.is_done():
        msg = await inter.followup.send(
            content=content,
            embed=embed,
            view=view,
            ephemeral=True,
            wait=True,
        )
        if delete_after and delete_after > 0:
            asyncio.create_task(_delete_message_later(msg, delete_after))
        return

    await inter.response.send_message(
        content=content,
        embed=embed,
        view=view,
        ephemeral=True,
    )
    if delete_after and delete_after > 0:
        asyncio.create_task(_delete_interaction_response_later(inter, delete_after))


async def _send_ephemeral_stream_notice(
    inter: discord.Interaction,
    embed: discord.Embed,
    delete_after: float = STREAM_EPHEMERAL_TIMEOUT_SECONDS,
) -> None:
    try:
        msg = await inter.followup.send(embed=embed, ephemeral=True, wait=True)
        if delete_after and delete_after > 0:
            asyncio.create_task(_delete_message_later(msg, delete_after))
    except Exception:
        try:
            if not inter.response.is_done():
                await inter.response.send_message(embed=embed, ephemeral=True)
        except Exception:
            pass


async def _edit_original_stream_notice(
    inter: discord.Interaction,
    embed: discord.Embed,
    view: Optional[View] = None,
    delete_after: float = STREAM_EPHEMERAL_TIMEOUT_SECONDS,
) -> None:
    if _interaction_is_current_main_panel(inter):
        await _send_ephemeral_stream_notice(inter, embed, delete_after)
        return

    await inter.edit_original_response(
        embed=embed,
        view=view if view is not None else View(),
        attachments=[],
    )

    if delete_after and delete_after > 0:
        asyncio.create_task(_delete_original_response_later(inter, delete_after))


def _load_history_entries() -> List[dict[str, Any]]:
    loaders = [
        getattr(core, "load_history", None),
        getattr(core, "get_history", None),
        getattr(core, "read_history", None),
    ]

    for loader in loaders:
        if callable(loader):
            try:
                data = loader()
                if isinstance(data, list):
                    return [entry for entry in data if isinstance(entry, dict)]
            except Exception:
                continue

    for attr_name in ("HISTORY", "watch_history", "history_cache"):
        data = getattr(core, attr_name, None)
        if isinstance(data, list):
            return [entry for entry in data if isinstance(entry, dict)]

    return []


def _history_entry_show_name(entry: dict[str, Any]) -> str:
    return str(
        entry.get("show_name")
        or entry.get("show")
        or entry.get("series")
        or entry.get("title")
        or "Unknown Show"
    )


def _history_entry_episode_name(entry: dict[str, Any]) -> str:
    return str(
        entry.get("episode_name")
        or entry.get("episode")
        or entry.get("name")
        or entry.get("label")
        or "Unknown Episode"
    )


def _history_entry_episode_index(entry: dict[str, Any]) -> int:
    raw = entry.get("episode_index")
    if raw is None:
        raw = entry.get("index")
    if raw is None:
        raw = entry.get("ep_index")

    try:
        return max(0, int(raw))
    except Exception:
        return 0


def _history_entry_action(entry: dict[str, Any]) -> str:
    trigger = str(entry.get("trigger") or entry.get("action") or "played")
    return core.TRIGGER_LABELS.get(trigger, trigger)


def _history_entry_stream_url(entry: dict[str, Any]) -> str:
    if entry.get("gf2_link"):
        return core.history_replay_url(entry["gf2_link"])
    return str(
        entry.get("stream_original_url")
        or entry.get("stream_url")
        or ""
    ).strip()


def _history_entry_stream_category(entry: dict[str, Any]) -> str:
    return str(
        entry.get("stream_category")
        or core.USER_STREAMS_CATEGORY
    ).strip()


def _history_entry_stream_source_type(entry: dict[str, Any]) -> str:
    return str(
        entry.get("stream_source_type")
        or ""
    ).strip().lower()


def _truncate_filename(name: str, limit: int = 38) -> str:
    if not name:
        return "Unknown"

    name = str(name).strip()

    if len(name) <= limit:
        return name

    return name[:limit].rstrip()


def _history_page_entries(page: int) -> tuple[List[dict[str, Any]], int]:
    history = list(reversed(_load_history_entries()))
    per_page = max(1, getattr(core, "HISTORY_ITEMS_PER_PAGE", 5))
    total_pages = max(1, (len(history) + per_page - 1) // per_page)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * per_page
    end = start + per_page
    return history[start:end], total_pages


def history_browser_embed(page: int = 0) -> discord.Embed:
    entries, total_pages = _history_page_entries(page)

    if not entries:
        return discord.Embed(
            title="📜  Watch History",
            description="No watch history yet.",
            color=COLOR_INFO,
        )

    lines: List[str] = []
    for idx, entry in enumerate(entries, start=1):
        show_name = _history_entry_show_name(entry)
        ep_name = _history_entry_episode_name(entry)
        ep_index = _history_entry_episode_index(entry)
        action = _history_entry_action(entry)
        stream_url = _history_entry_stream_url(entry)

        if stream_url:
            source_type = _history_entry_stream_source_type(entry)
            source_badge = _stream_source_badge(source_type)
            lines.append(
                f"`{idx}.` **{show_name}** — {ep_name[:70]}{source_badge}\n"
                f"      *{action}*"
            )
        else:
            lines.append(
                f"`{idx}.` **{show_name}** — Ep {ep_index + 1}: {ep_name[:70]}\n"
                f"      *{action}*"
            )

    embed = discord.Embed(
        title=f"📜  Watch History  ·  Page {page + 1} of {total_pages}",
        description="\n\n".join(lines),
        color=COLOR_BROWSE,
    )
    embed.set_footer(text="Click the matching numbered button below to play that entry")
    return embed


async def _play_history_entry(inter: discord.Interaction, entry: dict[str, Any]) -> None:
    if entry.get("online_episode"):
        await inter.response.defer()
        try:
            identity = entry["online_episode"].get("episode_id", "")
            if _is_stream_or_show_busy():
                core.queue_online_episode(identity, inter.user.display_name)
                message = "Episode added to queue."
            else:
                played = await core.tv.play_online_episode(entry["online_episode"], user=inter.user.display_name, trigger="history:selected")
                message = "Playing episode from history." if played else "Playback was replaced by another selection."
            await inter.edit_original_response(embed=discord.Embed(description=message, color=COLOR_INFO), view=View(), attachments=[])
        except Exception as exc:
            await inter.edit_original_response(embed=discord.Embed(title="Episode unavailable", description=str(exc)[:1000], color=COLOR_ERROR), view=View(), attachments=[])
        return

    stream_url = _history_entry_stream_url(entry)
    ep_name = _history_entry_episode_name(entry)

    if stream_url:
        stream_category = _history_entry_stream_category(entry)
        stream_source_type = _history_entry_stream_source_type(entry)
        play_now, reserved = await _reserve_stream_start(False)

        await inter.response.defer()

        try:
            if not play_now:
                _queue_stream_for_later(
                    ep_name,
                    stream_url,
                    inter.user.display_name,
                    stream_category,
                    stream_source_type,
                )

                if update_panel is not None:
                    await update_panel()

                await inter.edit_original_response(
                    embed=discord.Embed(
                        title="📑  Stream Queued from History",
                        description=(
                            f"**{ep_name}**\n"
                            f"Category: **{stream_category}**\n"
                            f"Type: **{_stream_source_label(stream_source_type)}**\n\n"
                            f"Something is already playing, so this will wait its turn."
                        ),
                        color=COLOR_QUEUE,
                    ),
                    view=View(),
                    attachments=[],
                )
                asyncio.create_task(_delete_original_response_later(inter))
                return

            if core.rumble_media.handles(stream_url):
                await inter.edit_original_response(
                    embed=discord.Embed(title="Loading Rumble", color=COLOR_INFO),
                    view=View(), attachments=[],
                )
                playback = await core.tv.start_rumble(stream_category, ep_name, stream_url)
                core.tv.log_rumble_start(stream_category, ep_name, stream_url, playback,
                                         "stream:history", inter.user.display_name)
                ep_name = playback.title or ep_name
            else:
                await core.tv.start_stream(stream_category, ep_name, stream_url, stream_source_type)
                if reserved:
                    await _release_stream_start_reservation()
                    reserved = False

                core.log_history(
                    f"Stream · {stream_category}",
                    ep_name,
                    0,
                    "stream:history",
                    user=inter.user.display_name,
                    stream_url=stream_url,
                    stream_original_url=stream_url,
                    stream_source_type=stream_source_type,
                    stream_category=stream_category,
                )

            await inter.edit_original_response(
                embed=discord.Embed(
                    title="▶  Replaying Stream from History",
                    description=f"**{ep_name}**\nCategory: **{stream_category}**",
                    color=COLOR_QUEUE,
                ),
                view=View(),
                attachments=[],
            )
            asyncio.create_task(_delete_original_response_later(inter, STREAM_HISTORY_REPLAY_DELETE_SECONDS))

            if get_tv_channel is not None and repost_panel is not None:
                channel = await get_tv_channel()
                await repost_panel(channel)
            return
        except core.rumble_media.RumbleError as exc:
            await inter.edit_original_response(
                embed=discord.Embed(title="Rumble playback unavailable", description=str(exc), color=COLOR_ERROR),
                view=View(), attachments=[],
            )
            return
        finally:
            if reserved:
                await _release_stream_start_reservation()

    show_name = _history_entry_show_name(entry)
    ep_index = _history_entry_episode_index(entry)

    shows = core.get_shows()
    if show_name not in shows:
        await inter.response.send_message(
            f"**{show_name}** is no longer in the library.",
            ephemeral=True,
        )
        return

    full_show_episodes = shows[show_name]
    if not full_show_episodes:
        await inter.response.send_message(
            f"**{show_name}** has no episodes available.",
            ephemeral=True,
        )
        return

    ep_index = max(0, min(ep_index, len(full_show_episodes) - 1))
    ep_name = full_show_episodes[ep_index].stem if ep_index < len(full_show_episodes) else ep_name

    await inter.response.defer()

    if _is_stream_or_show_busy():
        core.add_to_queue(
            show_name,
            ep_index,
            ep_name,
            inter.user.display_name,
        )

        if update_panel is not None:
            await update_panel()

        await inter.edit_original_response(
            embed=discord.Embed(
                title="📑  Added History Episode to Queue",
                description=(
                    f"**{show_name}**\n"
                    f"Ep {ep_index + 1}: {ep_name}\n\n"
                    f"Something is already playing, so this will wait its turn."
                ),
                color=COLOR_QUEUE,
            ),
            view=View(),
            attachments=[],
        )
        return

    async with core.player_lock:
        core.tv.load_show(show_name, full_show_episodes, start_index=ep_index)

    core.log_history(
        show_name,
        ep_name,
        ep_index,
        "history:selected",
        user=inter.user.display_name,
    )

    await inter.edit_original_response(
        embed=discord.Embed(
            title="▶  Playing from History",
            description=f"**{show_name}**\nEp {ep_index + 1}: {ep_name}",
            color=COLOR_QUEUE,
        ),
        view=View(),
        attachments=[],
    )

    if get_tv_channel is not None and repost_panel is not None:
        channel = await get_tv_channel()
        await repost_panel(channel)


def _try_set_fullscreen_on_player(player: Any) -> bool:
    if player is None:
        return False

    try:
        if hasattr(player, "set_fullscreen") and callable(player.set_fullscreen):
            player.set_fullscreen(True)
            return True
    except Exception:
        pass

    try:
        if hasattr(player, "set_fullscreen_mode") and callable(player.set_fullscreen_mode):
            player.set_fullscreen_mode(True)
            return True
    except Exception:
        pass

    try:
        if hasattr(player, "toggle_fullscreen") and callable(player.toggle_fullscreen):
            player.toggle_fullscreen()
            try:
                if hasattr(player, "set_fullscreen") and callable(player.set_fullscreen):
                    player.set_fullscreen(True)
            except Exception:
                pass
            return True
    except Exception:
        pass

    return False


def _run_fullscreen_fix() -> tuple[bool, str]:
    tv = getattr(core, "tv", None)
    if tv is None:
        return False, "TV player is not available."

    for method_name in ("force_fullscreen", "fullscreen_fix", "ensure_fullscreen"):
        method = getattr(tv, method_name, None)
        if callable(method):
            try:
                result = method()
                if result is False:
                    continue
                return True, "Forced VLC back into fullscreen."
            except Exception as e:
                return False, f"{method_name} failed: {e}"

    direct_players = [
        getattr(tv, "player", None),
        getattr(tv, "_player", None),
        getattr(tv, "media_player", None),
        getattr(tv, "_media_player", None),
    ]

    for player in direct_players:
        if _try_set_fullscreen_on_player(player):
            return True, "Forced VLC back into fullscreen."

    return False, "Could not find a fullscreen-capable VLC player handle."


def build_embed() -> discord.Embed:
    embed = _build_playback_embed()
    if core.tv.gf3_notice:
        embed.add_field(name="Goonflix show", value=core.tv.gf3_notice[:400], inline=False)
    return embed


def _build_playback_embed() -> discord.Embed:
    if not core.tv.current_show:
        e = discord.Embed(
            title=f"{core.PANEL_EMBED_TITLE_PREFIX}  TV Remote",
            description="Nothing playing — use the **Shows** menu to get started.",
            color=COLOR_INFO,
        )
        if core.tv.rumble_loading:
            e.description = "Loading Rumble"
        elif core.tv.last_error:
            e.add_field(name="Playback error", value=core.tv.last_error[:200], inline=False)
        e.set_footer(text=core.library_stats())
        return e

    is_stream = core.tv.current_media_kind == core.MEDIA_KIND_STREAM
    ep_idx = core.tv.get_current_ep_index()
    ep_tot = len(core.tv.episodes)
    raw_name = core.tv.get_current_ep_name() or "Unknown"

    if is_stream:
        ep_name = raw_name
    else:
        ep_name = _truncate_filename(raw_name, 38)

    vol = core.tv.get_effective_volume()
    cur_ms = core.tv.get_time_ms()
    len_ms = core.tv.get_length_ms()
    paused = core.tv.is_paused()
    status = "⏸  Paused" if paused else "▶  Playing"
    if is_stream and (core.tv.current_stream_title == core.STREAM_LOADING_TITLE or core.tv.current_stream_name == core.STREAM_LOADING_TITLE):
        status = "⏳  Loading"
    if core.tv._rumble_startup_token == core.tv._playback_token:
        status = "⏳  Loading Rumble"
    stremio_state = core.tv.submitted_stremio_state()
    if stremio_state is not None and status != "⏳  Loading":
        status = {
            core.vlc.State.NothingSpecial: "⏹  Idle",
            core.vlc.State.Opening: "⏳  Opening",
            core.vlc.State.Buffering: "⏳  Buffering",
            core.vlc.State.Playing: "▶  Playing",
            core.vlc.State.Paused: "⏸  Paused",
            core.vlc.State.Stopped: "⏹  Stopped",
            core.vlc.State.Ended: "⏹  Ended",
            core.vlc.State.Error: "⚠  Playback error",
        }.get(stremio_state, str(stremio_state))
    mode = MODE_LABELS.get(core.tv.shuffle_mode, "Normal")

    if paused:
        color = COLOR_PAUSED
    elif core.tv.shuffle_mode != core.SHUFFLE_OFF:
        color = COLOR_QUEUE
    else:
        color = COLOR_BROWSE

    if core.tv.is_current_youtube_live():
        progress = "`LIVE` " + "█" * core.PROGRESS_BAR_SIZE
    elif len_ms > 0:
        bar = core.progress_bar(cur_ms, len_ms)
        progress = f"`{core.format_ms(cur_ms)}` {bar} `{core.format_ms(len_ms)}`"
    elif is_stream:
        progress = f"`{core.format_ms(cur_ms)}` " + "░" * core.PROGRESS_BAR_SIZE + " `--:--`"
    else:
        progress = "`--:-- " + "░" * core.PROGRESS_BAR_SIZE + " --:--`"

    source_type = getattr(core.tv, "current_stream_source_type", "") if is_stream else ""
    if is_stream and source_type == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify"):
        title = "Spotify Mode"
    else:
        title = str(core.tv.current_show or "TV Remote")

    e = discord.Embed(
        title=f"{core.PANEL_EMBED_TITLE_PREFIX}  {title}  •  🔊 {vol}%",
        color=color,
    )

    e.add_field(name="Status", value=status, inline=True)
    if core.tv.rumble_loading and core.tv._rumble_startup_token != core.tv._playback_token:
        e.add_field(name="Rumble", value="Loading Rumble", inline=True)
    if is_stream:
        category_name = "Artist" if source_type == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify") else "Category"
        e.add_field(name=category_name, value=core.tv.current_stream_category or "Unknown", inline=True)
        e.add_field(name="Mode", value=mode, inline=True)
        e.add_field(name="Now Playing", value=f"**{ep_name}**", inline=False)
    else:
        e.add_field(name="Episode", value=f"{ep_idx + 1} of {ep_tot}", inline=True)
        e.add_field(name="Mode", value=mode, inline=True)
        e.add_field(name="Now Playing", value=f"**{ep_name}**", inline=False)

    e.add_field(name="Progress", value=progress, inline=False)

    playlist = core.tv.gf3_session
    if playlist is not None:
        episode = playlist.episode
        where = f"Season {episode['season']}, episode {episode['episode']}" if episode else "Loading episodes"
        e.add_field(
            name="GF playlist",
            value=f"**{playlist.title}** · {where}\nSkip advances episodes. Use Stop to play the queue now.",
            inline=False,
        )
    if core.tv.can_replay_gf2():
        e.add_field(name="GF2 replay", value=GF2_REPLAY_LABELS[core.tv.gf2_replay.mode], inline=True)

    if core.play_queue:
        q = core.play_queue[0]
        queue_label_fn = getattr(core, "get_queue_quantity_label", None)
        if callable(queue_label_fn):
            qty = str(queue_label_fn(q))
        else:
            qty = f"+{len(core.play_queue) - 1} more" if len(core.play_queue) > 1 else "only item"
        if q.get("media_kind") == core.MEDIA_KIND_STREAM:
            source_type = str(q.get("stream_source_type") or "").lower()
            source_label = _stream_source_label(source_type)
            queue_value = (
                f"**{str(q.get('stream_name') or 'Queued Stream')[:40]}** — {source_label}\n"
                f"{str(q.get('stream_category') or core.USER_STREAMS_CATEGORY)}\n({qty} in queue)"
            )
        else:
            queue_value = (
                f"**{q['show_name']}** — Ep {q['episode_index'] + 1}: "
                f"{q['episode_name'][:40]}\n({qty} in queue)"
            )
        e.add_field(
            name="After GF playlist" if playlist is not None else "⏭  Up Next (Queue)",
            value=queue_value,
            inline=False,
        )

    youtube_status = core.tv.youtube_feature_status()
    if youtube_status:
        e.add_field(name="YouTube", value="\n".join(youtube_status), inline=False)

    if core.tv.last_error:
        e.add_field(name="⚠️ Error", value=core.tv.last_error[:200], inline=False)

    footer = core.library_stats()
    if (
        not is_stream
        and getattr(core, "INTRODB_SKIP_ENABLED", False)
        and getattr(core, "introdb_tools", None) is not None
    ):
        intro_bits = []
        if getattr(core, "INTRODB_SKIP_INTROS", False):
            intro_bits.append("intro")
        if getattr(core, "INTRODB_SKIP_OUTROS", False):
            intro_bits.append("outro")
        if getattr(core, "INTRODB_SKIP_RECAPS", False):
            intro_bits.append("recap")
        if getattr(core, "INTRODB_SKIP_PREVIEWS", False):
            intro_bits.append("preview")
        if intro_bits:
            footer += "  ·  TheIntroDB auto-skip: " + "/".join(intro_bits)
    if core.tv.shuffle_mode == core.SHUFFLE_EPISODES and not is_stream:
        footer += "  ·  Random episode in current show"
    elif core.tv.shuffle_mode == core.SHUFFLE_SHOWS and not is_stream:
        footer += "  ·  Random show + random episode"
    elif core.tv.shuffle_mode == core.SHUFFLE_EPISODES and is_stream:
        footer += "  ·  Shuffle queue"
    elif core.tv.shuffle_mode == core.SHUFFLE_SHOWS and is_stream:
        footer += "  ·  Random queued stream/song/video"

    if is_stream:
        if getattr(core.tv, "current_stream_source_type", "") == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify"):
            footer += f"  ·  Spotify metadata from Web API · playback opened in {getattr(core, 'SPOTIFY_BROWSER_LABEL', 'browser')}"
        else:
            footer += "  ·  Stream loaded from Streams.json"
    e.set_footer(text=footer)
    return e


def main_panel_embed_or_none() -> Optional[discord.Embed]:
    """Return the main panel embed only when the panel is visible.

    Hidden panel mode should keep the button-only panel hidden during normal
    button interactions. Only the explicit Show Panel toggle should bring the
    embed back.
    """
    return None if core.PANEL_HIDDEN else build_embed()


async def _defer_component_interaction_safely(
    inter: discord.Interaction,
    action_name: str = "button",
) -> bool:
    """Acknowledge a component click before doing work that may edit the panel later."""
    if inter.response.is_done():
        return True

    try:
        await inter.response.defer()
        return True
    except discord.NotFound as e:
        # Discord can expire interaction tokens if the event loop was delayed or
        # Discord had a short 503 outage. Once this happens, this click cannot be
        # answered, so callers should stop instead of doing slow work and logging
        # a second traceback.
        try:
            core.log.warning("%s interaction expired before defer: %s", action_name, e)
        except Exception:
            pass
        return False
    except discord.HTTPException as e:
        try:
            core.log.warning("%s interaction defer failed: %s", action_name, e)
        except Exception:
            pass
        return False


async def _edit_component_message_safely(
    inter: discord.Interaction,
    *,
    action_name: str = "browser",
    expired_notice: str = "That browser expired. Open **Shows** again and try once more.",
    **kwargs: Any,
) -> bool:
    """Edit the message for a component interaction without noisy 10008/10062 tracebacks."""
    try:
        if inter.response.is_done():
            await inter.edit_original_response(**kwargs)
        else:
            await inter.response.edit_message(**kwargs)
        return True
    except discord.NotFound as e:
        try:
            core.log.warning("%s message/interaction expired before edit: %s", action_name, e)
        except Exception:
            pass

        try:
            if not inter.response.is_done():
                await inter.response.send_message(expired_notice, ephemeral=True)
            else:
                msg = await inter.followup.send(expired_notice, ephemeral=True, wait=True)
                asyncio.create_task(_delete_message_later(msg))
        except Exception:
            pass
        return False
    except discord.HTTPException as e:
        try:
            core.log.warning("%s edit failed: %s", action_name, e)
        except Exception:
            pass
        return False


class HistoryView(View):
    def __init__(self, page: int = 0) -> None:
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.page = max(0, int(page or 0))

        entries, total_pages = _history_page_entries(self.page)

        for idx, entry in enumerate(entries, start=1):
            btn = Button(label=str(idx), style=discord.ButtonStyle.primary, row=0)
            btn.callback = self._make_entry_cb(entry)
            self.add_item(btn)

        if self.page > 0:
            prev_btn = Button(label="⬅", style=discord.ButtonStyle.secondary, row=1)
            prev_btn.callback = self._make_page_cb(self.page - 1)
            self.add_item(prev_btn)

        if self.page < total_pages - 1:
            next_btn = Button(label="➡", style=discord.ButtonStyle.secondary, row=1)
            next_btn.callback = self._make_page_cb(self.page + 1)
            self.add_item(next_btn)

    def _make_entry_cb(self, entry: dict[str, Any]):
        async def cb(inter: discord.Interaction) -> None:
            await _play_history_entry(inter, dict(entry))
        return cb

    def _make_page_cb(self, new_page: int):
        async def cb(inter: discord.Interaction) -> None:
            if not await _defer_component_interaction_safely(inter, "history page"):
                return
            await _edit_component_message_safely(
                inter,
                action_name="history page",
                embed=history_browser_embed(new_page),
                view=HistoryView(new_page),
                attachments=[],
            )
        return cb


class SuggestionModal(discord.ui.Modal, title="Suggest a Show"):
    show_input = discord.ui.TextInput(
        label="Show Name",
        placeholder="e.g. Breaking Bad, The Sopranos, Severance…",
        min_length=1,
        max_length=100,
    )

    async def on_submit(self, inter: discord.Interaction) -> None:
        name = self.show_input.value.strip()
        if not name:
            await inter.response.send_message("Please enter a show name.", ephemeral=True)
            return

        # A channel send plus two reaction requests can exceed Discord's short
        # interaction acknowledgement window. Acknowledge first, then do the work.
        await inter.response.defer(ephemeral=True)

        suggestions = core.load_suggestions()
        entry = {
            "show_name": name,
            "suggested_by": inter.user.display_name,
            "timestamp": time.time(),
            "message_id": None,
        }
        suggestions.append(entry)
        await asyncio.to_thread(core.save_suggestions, suggestions)

        posted = False
        try:
            if get_tv_channel is None:
                raise RuntimeError("get_tv_channel callback is not wired")
            channel = await get_tv_channel()
            msg = await channel.send(
                embed=discord.Embed(
                    title="💡  New Show Suggestion",
                    description=f"**{name}**\nSuggested by {inter.user.display_name}",
                    color=COLOR_PAUSED,
                ).set_footer(text="React ✅ to upvote  ·  React ❌ to downvote"),
                silent=True,
            )
            await msg.add_reaction("✅")
            await msg.add_reaction("❌")
            entry["message_id"] = msg.id
            await asyncio.to_thread(core.save_suggestions, suggestions)
            posted = True
        except Exception as e:
            core.log.warning("Could not post suggestion: %s", e)

        if posted:
            content = f"✅ **{name}** has been posted to chat for everyone to vote on!"
        else:
            content = (
                f"⚠️ **{name}** was saved, but Discord would not let me post the "
                "voting message. It will remain in the suggestions file."
            )

        await inter.edit_original_response(content=content)


class SuggestionsView(View):
    def __init__(self) -> None:
        super().__init__(timeout=120)

    @discord.ui.button(label="➕  Suggest a Show", style=discord.ButtonStyle.primary, row=0)
    async def add_suggestion(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_modal(SuggestionModal())


async def _start_submitted_stream(
    category: str,
    name: str,
    url: str,
    source_type: str,
    added_by: str,
    *,
    reserved: bool,
    youtube_metadata: Optional[dict[str, str]] = None,
    gf2_replay: Optional[str] = None,
) -> tuple[str, str]:
    if core.rumble_media.handles(url):
        try:
            playback = await core.tv.start_rumble(category, name, url, gf2_replay=gf2_replay)
            core.tv.log_rumble_start(category, name, url, playback, "stream:selected", added_by)
        finally:
            if reserved:
                await _release_stream_start_reservation()
        if update_panel is not None:
            await update_panel()
        return playback.title or name, core.STREAM_SOURCE_DIRECT

    try:
        await core.tv.start_stream(
            category, name, url, source_type, youtube_metadata=youtube_metadata, gf2_replay=gf2_replay,
        )
    finally:
        if reserved:
            await _release_stream_start_reservation()

    played_name = core.tv.current_stream_title or core.tv.current_stream_name or name
    played_category = core.tv.current_stream_category or category
    played_source_type = core.tv.current_stream_source_type or source_type
    played_url = core.tv.current_stream_original_url or url

    core.log_history(
        f"Stream · {played_category}",
        played_name,
        0,
        "stream:selected",
        user=added_by,
        stream_url=played_url,
        stream_original_url=played_url,
        stream_source_type=played_source_type,
        stream_category=played_category,
        stream_title=core.tv.current_stream_title or played_name,
        stream_uploader=core.tv.current_stream_uploader or played_category,
    )

    if repost_panel is not None and get_tv_channel is not None:
        channel = await get_tv_channel()
        await repost_panel(channel)
    elif update_panel is not None:
        await update_panel()

    return played_name, played_source_type


async def submit_gf3_show(token: str, title: str, *, saved=False) -> bool:
    if not saved:
        try:
            core.remember_show(token, title)
        except OSError:
            core.log.exception("Could not save Stremio playlist")
    play_now, reserved = await _reserve_stream_start()
    try:
        if play_now and core.tv.current_media_kind == core.MEDIA_KIND_SHOW and core.tv.current_show:
            await core.tv._play_queue_item({"gf3_token": token, "stream_name": title})
        else:
            core.add_stream_to_queue(title, "", "GF share", "Goonflix show", core.STREAM_SOURCE_DIRECT,
                                     extra_fields={"gf3_token": token}, auto_prefetch=False)
            if play_now:
                await core.tv._play_next_queue_item()
    finally:
        if reserved:
            await _release_stream_start_reservation()
    return play_now


def movie_label(movie):
    year = movie["year"]
    return f"{movie['title']} ({year})" if year else movie["title"]


async def submit_movie(movie):
    return await submit_browser_video(
        movie["url"], "Stremio", source_type=core.gf2_media.source_type(movie["url"]),
        gf2_replay=core.gf2_media.default_replay(movie["url"]), display_name=movie_label(movie))


class MovieSelect(Select):
    def __init__(self, rows, page):
        start = page * core.SHOWS_PER_PAGE
        entries = list(rows.items())[start:start + core.SHOWS_PER_PAGE]
        options = [discord.SelectOption(label=row["label"][:100], value=key)
                   for key, row in entries]
        super().__init__(placeholder="Choose a movie", disabled=not options, row=0,
                         options=options or [discord.SelectOption(label="No movies yet")])

    async def callback(self, inter):
        if not await _defer_component_interaction_safely(inter, "Stremio movie"):
            return
        movie = core.movie_rows().get(self.values[0])
        if not movie:
            message = "This movie is unavailable. Reopen Movies to refresh."
        else:
            try:
                result = await submit_movie(movie)
                action = "Queued" if result == "queued" else "Starting"
                message = f"{action} {movie_label(movie)}."
            except Exception:
                core.log.warning("Could not play saved movie")
                message = "Playback failed. The movie is still saved."
        await inter.followup.send(message, ephemeral=True)



async def submit_browser_video(
    url: str, added_by: str, *, source_type: str = core.STREAM_SOURCE_YOUTUBE, gf2_replay: Optional[str] = None,
    display_name: Optional[str] = None,
) -> str:
    category = core.USER_STREAMS_CATEGORY
    name = display_name or ("YouTube Stream" if source_type == core.STREAM_SOURCE_YOUTUBE else (core.urlparse(url).hostname or "Shared Video"))
    play_now, reserved = await _reserve_stream_start()
    if not play_now:
        _queue_stream_for_later(name, url, added_by, category, source_type, gf2_replay=gf2_replay)
        if update_panel is not None:
            await update_panel()
        return "queued"

    await _start_submitted_stream(category, name, url, source_type, added_by,
                                  reserved=reserved, gf2_replay=gf2_replay)
    return "starting"


class StreamSubmitModal(discord.ui.Modal, title="Play Stream"):
    stream_url = discord.ui.TextInput(
        label="YouTube or Stream URL",
        placeholder="Paste a YouTube link or direct network stream link",
        min_length=1,
        max_length=500,
    )

    def __init__(
        self,
        force_queue: bool = False,
        *,
        force_play: bool = False,
        play_next: bool = False,
        close_source_on_submit: bool = False,
        source_message: Any = None,
    ) -> None:
        super().__init__()
        self.force_queue = force_queue
        self.force_play = force_play
        self.play_next = play_next
        self.close_source_on_submit = close_source_on_submit
        self.source_message = source_message

    async def on_submit(self, inter: discord.Interaction) -> None:
        url = self.stream_url.value.strip()

        if not url:
            await inter.response.send_message("Please enter a YouTube or stream URL.", ephemeral=True)
            return

        await inter.response.defer(ephemeral=True)

        if self.close_source_on_submit:
            asyncio.create_task(_delete_source_message_later(inter, source_message=self.source_message))

        if spotify_tools.is_spotify_url(url):
            source_type = core.STREAM_SOURCE_SPOTIFY
        elif yt_tools.is_youtube_url(url):
            source_type = core.STREAM_SOURCE_YOUTUBE
        else:
            source_type = core.STREAM_SOURCE_DIRECT

        if self.force_play:
            play_now, reserved = True, False
        else:
            play_now, reserved = await _reserve_stream_start(self.force_queue)

        spotify_is_collection = False
        if source_type == core.STREAM_SOURCE_SPOTIFY:
            checker = getattr(core, "is_spotify_collection_url", None)
            if callable(checker):
                try:
                    spotify_is_collection = bool(checker(url))
                except Exception:
                    spotify_is_collection = False

        youtube_is_playlist = False
        if source_type == core.STREAM_SOURCE_YOUTUBE:
            checker = getattr(core, "is_youtube_playlist_url", None)
            if callable(checker):
                try:
                    youtube_is_playlist = bool(checker(url))
                except Exception:
                    youtube_is_playlist = False

        spotify_collection_items = await _get_spotify_collection_items_if_needed(url, source_type)
        spotify_collection_total = _spotify_collection_total_from_items(spotify_collection_items)
        spotify_collection_type = _spotify_collection_type_from_items(spotify_collection_items)
        spotify_collection_name = _spotify_collection_name_from_items(
            spotify_collection_items,
            "Spotify Album" if spotify_collection_type == "album" else "Spotify Playlist",
        )

        if spotify_is_collection and not spotify_collection_items:
            if reserved:
                await _release_stream_start_reservation()
            await _send_ephemeral_stream_notice(
                inter,
                discord.Embed(
                    title="⚠️  Could Not Load Spotify Playlist",
                    description=(
                        "No tracks came back from Spotify. The playlist/album may be private, deleted, empty, "
                        "or blocked from the current Spotify scraper login."
                    ),
                    color=COLOR_ERROR,
                ),
            )
            return

        derived_name = url
        try:
            if source_type == core.STREAM_SOURCE_SPOTIFY and spotify_collection_items:
                derived_name = spotify_collection_name
            elif source_type == core.STREAM_SOURCE_SPOTIFY:
                meta = await asyncio.to_thread(spotify_tools.prepare_spotify_track_metadata, url)
                derived_name = meta.get("display_title") or "Spotify Track"
            elif source_type == core.STREAM_SOURCE_YOUTUBE:
                derived_name = "YouTube Stream"
            else:
                from urllib.parse import urlparse
                parsed = urlparse(url)
                derived_name = parsed.netloc or parsed.path or "Network Stream"
        except Exception:
            if source_type == core.STREAM_SOURCE_SPOTIFY and spotify_collection_items:
                derived_name = spotify_collection_name
            elif source_type == core.STREAM_SOURCE_SPOTIFY:
                derived_name = "Spotify Track"
            elif source_type == core.STREAM_SOURCE_YOUTUBE:
                derived_name = "YouTube Stream"
            else:
                derived_name = "Network Stream"

        if source_type == core.STREAM_SOURCE_SPOTIFY:
            fallback_name = "Spotify Track"
        elif source_type == core.STREAM_SOURCE_YOUTUBE:
            fallback_name = "YouTube Stream"
        else:
            fallback_name = "Network Stream"

        derived_name = (derived_name or "").strip()[:100] or fallback_name

        playlist_items = await _get_youtube_playlist_items_if_needed(url, source_type)
        playlist_total = _playlist_total_from_items(playlist_items)
        youtube_playlist_saved: Optional[bool] = None
        youtube_playlist_save_note = ""

        if youtube_is_playlist and not playlist_items:
            if reserved:
                await _release_stream_start_reservation()
            await _send_ephemeral_stream_notice(
                inter,
                discord.Embed(
                    title="⚠️  Could Not Load YouTube Playlist",
                    description=(
                        "That link is a YouTube playlist, but no videos came back from the lightweight playlist lookup. "
                        "I did not try to resolve the playlist URL as a single video, so yt-dlp will not spam retries."
                    ),
                    color=COLOR_ERROR,
                ),
            )
            return

        if youtube_is_playlist:
            playlist_name = _youtube_playlist_name_from_items(playlist_items, url)
            saver = getattr(core, "add_youtube_playlist_to_streams", None)
            if callable(saver):
                try:
                    youtube_playlist_saved = await asyncio.to_thread(
                        saver,
                        playlist_name,
                        url,
                        inter.user.display_name,
                    )
                    youtube_playlist_save_note = _youtube_playlist_save_note(youtube_playlist_saved)
                except Exception as e:
                    youtube_playlist_save_note = "\nCould not save playlist to **YT-Playlists**."
                    try:
                        core.log.warning("Could not save submitted YouTube playlist: %s", e)
                    except Exception:
                        pass

        play_url = url
        play_name = derived_name
        play_category = core.USER_STREAMS_CATEGORY
        play_youtube_metadata: dict[str, str] = {}
        queued_playlist_count = 0
        queued_spotify_collection_count = 0

        if playlist_items:
            first_playlist_item = playlist_items[0]
            play_url = str(first_playlist_item.get("url") or url).strip() or url
            play_name = _playlist_entry_name(first_playlist_item, derived_name)
            play_category = _playlist_entry_category(first_playlist_item, core.USER_STREAMS_CATEGORY)
            play_youtube_metadata = _playlist_entry_playback_metadata(first_playlist_item)
        elif spotify_collection_items:
            first_spotify_item = spotify_collection_items[0]
            play_url = str(first_spotify_item.get("url") or first_spotify_item.get("open_url") or url).strip() or url
            play_name = _spotify_entry_name(first_spotify_item, derived_name)
            play_category = _spotify_entry_category(first_spotify_item, core.USER_STREAMS_CATEGORY)

        try:
            if not play_now:
                queued_items: list[Any] = []

                if playlist_items:
                    queued = _queue_youtube_playlist_items(
                        playlist_items,
                        added_by=inter.user.display_name,
                        stream_category=core.USER_STREAMS_CATEGORY,
                        start_index=0,
                        playlist_url=url,
                    )
                    queued_playlist_count = len(queued)
                    queued_items.extend(queued)
                elif spotify_collection_items:
                    queued = _queue_spotify_collection_items(
                        spotify_collection_items,
                        added_by=inter.user.display_name,
                        stream_category=core.USER_STREAMS_CATEGORY,
                        start_index=0,
                        collection_url=url,
                    )
                    queued_spotify_collection_count = len(queued)
                    queued_items.extend(queued)
                else:
                    queued_item = _queue_stream_for_later(
                        derived_name,
                        url,
                        inter.user.display_name,
                        core.USER_STREAMS_CATEGORY,
                        source_type,
                    )
                    if queued_item is not None:
                        queued_items.append(queued_item)

                moved_next_count = _move_queued_items_to_next(queued_items) if self.play_next else 0

                if update_panel is not None:
                    await update_panel()

                pretty_source = _stream_source_label(source_type)
                if playlist_items:
                    queue_note = (
                        f"Playlist found: **{_playlist_total_label(playlist_total)}**. "
                        f"Queued **{queued_playlist_count}** video(s) for the rolling buffer. "
                        f"Playlist videos are saved with metadata; yt-dlp resolves a video only when it is about to play."
                        f"{youtube_playlist_save_note}"
                    )
                    notice_title = "⏭  YouTube Playlist Queued Next" if moved_next_count else "📑  YouTube Playlist Queued"
                    notice_name = play_name
                elif spotify_collection_items:
                    queue_note = (
                        f"{('Album' if spotify_collection_type == 'album' else 'Playlist')} found: "
                        f"**{_spotify_collection_total_label(spotify_collection_total, spotify_collection_type)}**. "
                        f"Queued **{queued_spotify_collection_count}** track(s) for the rolling buffer. "
                        f"Only the next 2 Spotify tracks prepare lyrics in the background."
                    )
                    notice_title = (
                        f"⏭  Spotify {'Album' if spotify_collection_type == 'album' else 'Playlist'} Queued Next"
                        if moved_next_count
                        else _spotify_collection_title(spotify_collection_type, queued=True)
                    )
                    notice_name = spotify_collection_name
                elif source_type == core.STREAM_SOURCE_YOUTUBE:
                    queue_note = (
                        "yt-dlp will resolve it only when its turn comes, so no hidden YouTube request runs in the background."
                        f"{youtube_playlist_save_note}"
                    )
                    notice_title = "⏭  Stream Queued Next" if moved_next_count else "📑  Stream Queued"
                    notice_name = derived_name
                elif source_type == core.STREAM_SOURCE_SPOTIFY:
                    queue_note = f"Spotify metadata is saved now. It will open in {getattr(core, 'SPOTIFY_BROWSER_LABEL', 'the browser')} when its turn comes."
                    notice_title = "⏭  Stream Queued Next" if moved_next_count else "📑  Stream Queued"
                    notice_name = derived_name
                else:
                    queue_note = "It will play automatically after the current stream ends."
                    notice_title = "⏭  Stream Queued Next" if moved_next_count else "📑  Stream Queued"
                    notice_name = derived_name

                await _send_ephemeral_stream_notice(
                    inter,
                    discord.Embed(
                        title=notice_title,
                        description=(
                            f"**{notice_name}**\n"
                            f"Type: **{pretty_source}**\n\n"
                            f"{queue_note}"
                        ),
                        color=COLOR_QUEUE,
                    ),
                )
                return

            if playlist_items:
                queued_playlist_count = len(
                    _queue_youtube_playlist_items(
                        playlist_items,
                        added_by=inter.user.display_name,
                        stream_category=core.USER_STREAMS_CATEGORY,
                        start_index=1,
                        playlist_url=url,
                        auto_prefetch=False,
                    )
                )
            elif spotify_collection_items:
                queued_spotify_collection_count = len(
                    _queue_spotify_collection_items(
                        spotify_collection_items,
                        added_by=inter.user.display_name,
                        stream_category=core.USER_STREAMS_CATEGORY,
                        start_index=1,
                        collection_url=url,
                    )
                )

            is_rumble = core.rumble_media.handles(play_url)
            if self.force_play and not is_rumble and core.tv.current_media_kind == core.MEDIA_KIND_STREAM:
                await core.tv.prepare_for_immediate_stream_replacement()

            start_reserved = reserved
            reserved = False
            played_name, played_source_type = await _start_submitted_stream(
                play_category,
                play_name,
                play_url,
                source_type,
                inter.user.display_name,
                reserved=start_reserved,
                youtube_metadata=play_youtube_metadata,
            )

            pretty_source = "Rumble" if is_rumble else _stream_source_label(played_source_type)

            if playlist_items:
                playlist_note = (
                    f"\n\nPlaylist found: **{_playlist_total_label(playlist_total)}**. "
                    f"Added **{queued_playlist_count}** upcoming video(s) to the rolling queue."
                    f"{youtube_playlist_save_note}"
                )
            elif spotify_collection_items:
                playlist_note = (
                    f"\n\n{('Album' if spotify_collection_type == 'album' else 'Playlist')} found: "
                    f"**{_spotify_collection_total_label(spotify_collection_total, spotify_collection_type)}**. "
                    f"Added **{queued_spotify_collection_count}** upcoming track(s) to the rolling queue."
                )
            else:
                playlist_note = youtube_playlist_save_note if youtube_is_playlist else ""

            await _send_ephemeral_stream_notice(
                inter,
                discord.Embed(
                    title="📡  Playing Stream",
                    description=(
                        f"Type: **{pretty_source}**{playlist_note}\n\n"
                        + ("VLC started playback." if is_rumble else
                           "VLC is opening the stream and forcing it to the front/fullscreen.")
                    ),
                    color=COLOR_QUEUE,
                ),
            )
        except Exception as e:
            if reserved:
                await _release_stream_start_reservation()
            core.log.warning("Could not play submitted stream: %s", e)
            await _send_ephemeral_stream_notice(
                inter,
                discord.Embed(
                    title="⚠️  Could Not Play Stream",
                    description=str(e),
                    color=COLOR_ERROR,
                ),
            )


class StreamAddChoiceView(View):
    def __init__(self) -> None:
        super().__init__(timeout=60)

    @discord.ui.button(label="Play Now", style=discord.ButtonStyle.success, row=0)
    async def play_now(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_modal(
            StreamSubmitModal(
                force_queue=False,
                force_play=True,
                close_source_on_submit=True,
                source_message=inter.message,
            )
        )

    @discord.ui.button(label="Play next", style=discord.ButtonStyle.primary, row=0)
    async def play_next(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_modal(
            StreamSubmitModal(
                force_queue=True,
                play_next=True,
                close_source_on_submit=True,
                source_message=inter.message,
            )
        )

    @discord.ui.button(label="Add to queue", style=discord.ButtonStyle.secondary, row=0)
    async def add_to_queue(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_modal(
            StreamSubmitModal(
                force_queue=True,
                close_source_on_submit=True,
                source_message=inter.message,
            )
        )


class QueueView(View):
    def __init__(self) -> None:
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self._sync_buttons()

    def _sync_buttons(self) -> "QueueView":
        for item in self.children:
            cid = getattr(item, "custom_id", None)
            if cid in ("qv_playnext", "qv_clear"):
                item.disabled = len(core.play_queue) == 0
        return self

    @discord.ui.button(
        label="➕  Browse to Add",
        style=discord.ButtonStyle.primary,
        custom_id="qv_browse",
        row=0,
    )
    async def browse_to_add(self, inter: discord.Interaction, btn: Button) -> None:
        shows = core.get_browse_shows()
        if not shows:
            await inter.response.send_message("No shows found!", ephemeral=True)
            return

        await _edit_component_message_safely(
            inter,
            action_name="queue browse to add",
            embed=show_browser_embed(shows, 0, queue_mode=True),
            view=ShowBrowserView(shows, 0, queue_mode=True),
            attachments=[],
        )

    @discord.ui.button(
        label="▶  Play Next Now",
        style=discord.ButtonStyle.success,
        custom_id="qv_playnext",
        row=0,
    )
    async def play_next_now(self, inter: discord.Interaction, btn: Button) -> None:
        if not await _defer_component_interaction_safely(inter, "queue play next"):
            return

        if not core.play_queue:
            await _edit_component_message_safely(
                inter,
                action_name="queue play next empty",
                embed=core.build_queue_embed(),
                view=self._sync_buttons(),
                attachments=[],
            )
            return

        item = core.play_queue[0]
        if item.get("gf3_token"):
            core.play_queue.pop(0)
            core.save_queue()

        try:
            played = await core.tv._play_queue_item(item)
        except Exception as e:
            played = False
            error_text = str(e)
        else:
            error_text = ""

        if not played:
            await _edit_component_message_safely(
                inter,
                action_name="queue play next failed",
                embed=discord.Embed(
                    title="⚠️  Queue Item Failed",
                    description=error_text or "That queued item could not be played.",
                    color=COLOR_ERROR,
                ),
                view=self._sync_buttons(),
                attachments=[],
            )
            return

        queue_id = str(item.get("queue_id") or "").strip() if isinstance(item, dict) else ""
        if queue_id:
            core.play_queue[:] = [
                queued for queued in core.play_queue
                if str(queued.get("queue_id") or "").strip() != queue_id
            ]
        elif core.play_queue and core.play_queue[0] == item:
            core.play_queue.pop(0)
        core.save_queue()

        if isinstance(item, dict) and item.get("media_kind") == core.MEDIA_KIND_STREAM:
            desc = (
                f"**{core.tv.current_stream_title or core.tv.current_stream_name or item.get('stream_name', 'Queued Stream')}**\n"
                f"{core.tv.current_stream_category or item.get('stream_category', core.USER_STREAMS_CATEGORY)}\n\n"
                f"{len(core.play_queue)} item(s) remaining."
            )
        elif isinstance(item, dict):
            q_show = str(item.get("show_name") or "Unknown Show")
            episodes = core.get_shows().get(q_show, [])
            try:
                q_ep = max(0, min(int(item.get("episode_index", 0)), len(episodes) - 1)) if episodes else 0
            except Exception:
                q_ep = 0
            desc = (
                f"**{q_show}**\nEp {q_ep + 1}: {item.get('episode_name', 'Unknown Episode')}\n\n"
                f"{len(core.play_queue)} item(s) remaining."
            )
        else:
            desc = f"{len(core.play_queue)} item(s) remaining."

        await _edit_component_message_safely(
            inter,
            action_name="queue play next",
            embed=discord.Embed(
                title="▶  Loading from Queue",
                description=desc,
                color=COLOR_QUEUE,
            ),
            view=View(),
            attachments=[],
        )

        if get_tv_channel is not None and repost_panel is not None:
            channel = await get_tv_channel()
            await repost_panel(channel)
        elif update_panel is not None:
            await update_panel()

    @discord.ui.button(
        label="🗑  Clear Queue",
        style=discord.ButtonStyle.danger,
        custom_id="qv_clear",
        row=0,
    )
    async def clear_queue(self, inter: discord.Interaction, btn: Button) -> None:
        if not await _defer_component_interaction_safely(inter, "clear queue"):
            return

        clear_fn = getattr(core, "clear_queue", None)
        if callable(clear_fn):
            clear_fn(cancel_prefetch=True)
        else:
            core.play_queue.clear()
            core.save_queue()

        await _edit_component_message_safely(
            inter,
            action_name="clear queue",
            embed=core.build_queue_embed(),
            view=self._sync_buttons(),
            attachments=[],
        )

_SETTINGS_TOGGLES = {
    "english_audio": "English Audio",
    "subtitles": "Subtitles", "live_chat": "Live Chat", "comments": "Comments",
    "skip_intro": "Skip Intro", "skip_outro": "Skip Outro",
}
_SETTINGS_NUMBERS = {
    "chat_delay": ("Chat Delay", 120, " seconds"),
    "local_volume": ("Default Local Volume", 100, "%"),
    "stream_volume": ("Default Stream Volume", 200, "%"),
}


def _setting_enabled(key: str) -> bool:
    if key == "skip_intro":
        return core.INTRODB_SKIP_INTROS
    if key == "skip_outro":
        return core.INTRODB_SKIP_OUTROS
    return getattr(core.settings, key)


def settings_embed(note: str = "") -> discord.Embed:
    rows = [f"**{label}**  {'On' if _setting_enabled(key) else 'Off'}" for key, label in _SETTINGS_TOGGLES.items()]
    rows.append(f"**Chat Layout**  {'Side Panel' if core.settings.chat_layout == 'side' else 'Slow Mode'}")
    for key, (label, _, unit) in _SETTINGS_NUMBERS.items():
        rows.append(f"**{label}**  {getattr(core.settings, key)}{unit}")
    rows.append("English Audio: On prefers English; Off uses the first audio track. Changes apply now.")
    rows.append("Subtitles: English only; hidden when English is unavailable.")
    rows.append("Default volumes apply the next time the bot starts.")
    youtube_status = core.tv.youtube_feature_status()
    if youtube_status:
        rows.extend(("", "**Current YouTube video**", *youtube_status))
    if not core.tv.stream_normalization_available():
        rows.append("Stream normalization and boost above 100% are unavailable on this host or stream.")
    if note:
        rows.append(f"\n{note}")
    return discord.Embed(title="Settings", description="\n".join(rows), color=COLOR_QUEUE)


class SettingsNumberModal(discord.ui.Modal):
    def __init__(self, key: str) -> None:
        self.key = key
        label, self.maximum, _ = _SETTINGS_NUMBERS[key]
        super().__init__(title=label)
        self.amount = discord.ui.TextInput(
            label=f"Whole number from 0 to {self.maximum}",
            default=str(getattr(core.settings, key)), max_length=3,
        )
        self.add_item(self.amount)

    async def on_submit(self, inter: discord.Interaction) -> None:
        value = self.amount.value.strip()
        if not re.fullmatch(r"[0-9]{1,3}", value) or int(value) > self.maximum:
            await inter.response.send_message(f"Enter a whole number from 0 to {self.maximum}.", ephemeral=True)
            return
        try:
            core.update_tv_settings(**{self.key: int(value)})
        except OSError:
            core.log.warning("Could not save TV settings", exc_info=True)
            await inter.response.send_message("Could not save Settings.", ephemeral=True)
            return
        await inter.response.edit_message(embed=settings_embed(), view=TVSettingsView())


class TVSettingsView(View):
    def __init__(self) -> None:
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.menu = Select(placeholder="Change a setting", options=[
            *(discord.SelectOption(label=label, value=key) for key, label in _SETTINGS_TOGGLES.items()),
            discord.SelectOption(label="Chat Layout", value="chat_layout"),
            *(discord.SelectOption(label=label, value=key) for key, (label, _, _) in _SETTINGS_NUMBERS.items()),
            discord.SelectOption(label="Refresh Library", value="refresh"),
        ])
        self.menu.callback = self.change
        self.add_item(self.menu)

    async def change(self, inter: discord.Interaction) -> None:
        choice = self.menu.values[0]
        if choice in _SETTINGS_NUMBERS:
            await inter.response.send_modal(SettingsNumberModal(choice))
            return
        if choice == "refresh":
            await inter.response.defer()
            try:
                await asyncio.to_thread(core.load_shows_cache)
                await asyncio.to_thread(core.load_streams_cache)
                note = core.library_stats()
            except Exception:
                core.log.exception("Library refresh failed")
                note = "Could not refresh the library."
            await inter.edit_original_response(embed=settings_embed(note), view=TVSettingsView())
            if update_panel is not None:
                await update_panel()
            return
        try:
            if choice == "skip_intro":
                core.toggle_introdb_skip_intros()
            elif choice == "skip_outro":
                core.toggle_introdb_skip_outros()
            elif choice == "chat_layout":
                core.update_tv_settings(chat_layout="side" if core.settings.chat_layout == "slow" else "slow")
            else:
                core.update_tv_settings(**{choice: not _setting_enabled(choice)})
        except OSError:
            core.log.warning("Could not save TV settings", exc_info=True)
            await inter.response.send_message("Could not save Settings.", ephemeral=True)
            return
        await inter.response.edit_message(embed=settings_embed(), view=TVSettingsView())
        if choice in {"skip_intro", "skip_outro"} and update_panel is not None:
            await update_panel()


def _shows_menu_options() -> list[discord.SelectOption]:
    mode_label = MODE_LABELS.get(core.tv.shuffle_mode, "Normal")
    vol = core.tv.get_effective_volume()

    options = [
        discord.SelectOption(
            label="Browse Shows",
            value="browse",
            description="Open the show browser",
            emoji="📺",
        ),
        discord.SelectOption(
            label="TV Queue",
            value="queue",
            description="Open the current TV queue",
            emoji="📑",
        ),
        discord.SelectOption(
            label="Open Stream",
            value="streams",
            description="Browse live streams by category",
            emoji="📡",
        ),
        discord.SelectOption(
            label=f"Shuffle Mode ({mode_label})",
            value="shuffle",
            description="Cycle shuffle mode",
            emoji="🔀",
        ),
        discord.SelectOption(
            label=("Show Panel" if core.PANEL_HIDDEN else "Hide Panel"),
            value="toggle_panel",
            description=("Restore the panel embed" if core.PANEL_HIDDEN else "Hide the panel embed and keep the buttons"),
            emoji="🫥" if not core.PANEL_HIDDEN else "🪄",
        ),
        discord.SelectOption(
            label="Watch History",
            value="history",
            description="Show recent history",
            emoji="📜",
        ),
        discord.SelectOption(
            label="Settings", value="settings", description="Playback and display settings", emoji="⚙️",
        ),
        discord.SelectOption(
            label="Fullscreen Fix",
            value="fullscreen_fix",
            description="Force VLC back into fullscreen",
            emoji="🖥️",
        ),
        discord.SelectOption(
            label=f"Volume Up ({vol}%)",
            value="volup",
            description="Raise VLC volume by 10%",
            emoji="🔊",
        ),
        discord.SelectOption(
            label=f"Volume Down ({vol}%)",
            value="voldown",
            description="Lower VLC volume by 10%",
            emoji="🔉",
        ),
    ]
    if core.tv.can_replay_gf2():
        options.append(discord.SelectOption(label="GF2 Replay", value="gf2_replay", emoji="🔁"))
    return options


class GF2ReplayView(View):
    def __init__(self, replay: core.gf2_media.Replay) -> None:
        super().__init__(timeout=60)
        self.replay = replay
        for mode, label in GF2_REPLAY_LABELS.items():
            style = discord.ButtonStyle.primary if mode == replay.mode else discord.ButtonStyle.secondary
            button = Button(label=label, style=style)
            button.callback = self._choose(mode)
            self.add_item(button)

    def _choose(self, mode: str):
        async def apply(inter: discord.Interaction) -> None:
            if not await _defer_component_interaction_safely(inter, "GF2 replay"):
                return
            if await core.tv.set_gf2_replay(self.replay, mode):
                label = GF2_REPLAY_LABELS[mode]
                await inter.edit_original_response(content=f"GF2 replay is set to **{label}**.", view=None)
                if update_panel is not None:
                    await update_panel()
            else:
                await inter.edit_original_response(content="This GF2 video is no longer playing.", view=None)

        return apply


class ShowsMenu(Select):
    def __init__(self) -> None:

        super().__init__(
            placeholder="Shows & Streams",
            min_values=1,
            max_values=1,
            options=_shows_menu_options(),
            custom_id="shows_menu",
            row=1,
        )

    async def callback(self, inter: discord.Interaction) -> None:
        if not await ensure_live_panel(inter):
            return

        choice = self.values[0]

        if choice == "gf2_replay":
            replay = core.tv.gf2_replay
            if replay is None or not core.tv.can_replay_gf2():
                await inter.response.send_message("No GF2 video is available to replay.", ephemeral=True)
                return
            await inter.response.send_message(
                "Choose the replay mode for this video.", view=GF2ReplayView(replay), ephemeral=True,
            )
            return

        if choice == "browse":
            shows = core.get_browse_shows()
            if not shows:
                await inter.response.send_message("No shows found!", ephemeral=True)
                return
            await inter.response.send_message(
                embed=show_browser_embed(shows, 0),
                view=ShowBrowserView(shows, 0),
                ephemeral=True,
            )
            return

        if choice == "queue":
            await inter.response.send_message(
                embed=core.build_queue_embed(),
                view=QueueView(),
                ephemeral=True,
            )
            return

        if choice == "streams":
            await inter.response.send_message(
                embed=stream_category_browser_embed(0),
                view=StreamCategoryBrowserView(0),
                ephemeral=True,
            )
            return

        if choice == "shuffle":
            if core.tv.shuffle_mode == core.SHUFFLE_OFF:
                core.tv.shuffle_mode = core.SHUFFLE_EPISODES
            elif core.tv.shuffle_mode == core.SHUFFLE_EPISODES:
                core.tv.shuffle_mode = core.SHUFFLE_SHOWS
            else:
                core.tv.shuffle_mode = core.SHUFFLE_OFF

            core.log.info("Shuffle → %s", core.tv.shuffle_mode)
            core.save_state(core.tv)

            await inter.response.defer(ephemeral=True)

            if update_panel is not None:
                await update_panel()

            msg = await inter.followup.send(
                embed=discord.Embed(
                    title="🔀  Shuffle Mode Updated",
                    description=f"Now set to **{MODE_LABELS.get(core.tv.shuffle_mode, 'Normal')}**.",
                    color=COLOR_QUEUE,
                ),
                ephemeral=True,
                wait=True,
            )
            asyncio.create_task(_delete_message_later(msg))
            return

        if choice == "toggle_panel":
            core.PANEL_HIDDEN = not core.PANEL_HIDDEN
            core.save_state(core.tv)

            # Make hide/show instant by editing this panel interaction directly
            # instead of waiting for the global update queue/throttle.
            try:
                await inter.response.edit_message(
                    embed=None if core.PANEL_HIDDEN else build_embed(),
                    view=MainControlView().sync_state(),
                    attachments=[],
                )
            except discord.HTTPException:
                await inter.response.defer(ephemeral=True)
                if update_panel is not None:
                    await update_panel()

            return

        if choice == "settings":
            await inter.response.send_message(embed=settings_embed(), view=TVSettingsView(), ephemeral=True)
            return

        if choice == "history":
            await inter.response.send_message(
                embed=history_browser_embed(0),
                view=HistoryView(0),
                ephemeral=True,
            )
            return

        if choice == "fullscreen_fix":
            await inter.response.defer(ephemeral=True)

            ok = False
            details = ""

            async with core.player_lock:
                ok, details = _run_fullscreen_fix()

            if update_panel is not None:
                await update_panel()

            msg = await inter.followup.send(
                embed=discord.Embed(
                    title="🖥️  Fullscreen Fix",
                    description=details if details else ("Fullscreen restored." if ok else "Fullscreen fix could not be applied."),
                    color=COLOR_QUEUE if ok else COLOR_ERROR,
                ),
                ephemeral=True,
                wait=True,
            )
            asyncio.create_task(_delete_message_later(msg))
            return

        if choice in {"volup", "voldown"}:
            await inter.response.defer(ephemeral=True, thinking=True)
            async with core.player_lock:
                label, volume, applied = await asyncio.to_thread(
                    core.tv.adjust_mode_volume, 10 if choice == "volup" else -10,
                )
            description = f"**{label} volume** is now **{volume}%**."
            if not applied:
                description = f"**{label} volume** is unchanged."
                if volume is not None:
                    description = f"Could not set {label.lower()} volume. VLC is at **{volume}%**."
            await inter.edit_original_response(embed=discord.Embed(
                title="Volume Updated", description=description, color=COLOR_QUEUE,
            ))
            asyncio.create_task(_delete_interaction_response_later(inter))
            if update_panel is not None:
                await update_panel()



def _seek_media_name() -> str:
    if core.tv.current_media_kind == core.MEDIA_KIND_STREAM:
        return str(
            getattr(core.tv, "current_stream_title", None)
            or getattr(core.tv, "current_stream_name", None)
            or "Current Stream"
        ).strip()
    return str(core.tv.get_current_ep_name() or core.tv.current_show or "Current Video").strip()


def _seek_source_label(status: dict[str, Any]) -> str:
    if status.get("media_kind") != getattr(core, "MEDIA_KIND_STREAM", "stream"):
        return "Local video"

    source_type = str(status.get("source_type") or "").strip().lower()
    if source_type == getattr(core, "STREAM_SOURCE_YOUTUBE", "youtube"):
        return "YouTube video"
    if source_type == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify"):
        return "Spotify"
    return "Direct stream"


def build_seek_embed(
    *,
    notice: str = "",
    error: str = "",
    position_override_ms: Optional[int] = None,
) -> discord.Embed:
    status = core.tv.get_seek_status()
    available = bool(status.get("available"))
    current_ms = max(0, int(status.get("current_ms") or 0))
    length_ms = max(0, int(status.get("length_ms") or 0))
    if position_override_ms is not None and length_ms > 0:
        current_ms = max(0, min(length_ms, int(position_override_ms)))
    media_name = _truncate_filename(_seek_media_name(), 70)
    source_label = _seek_source_label(status)

    if available and length_ms > 0:
        bar = core.progress_bar(current_ms, length_ms)
        description = (
            f"**{media_name}**\n"
            f"{source_label}\n\n"
            f"`{core.format_ms(current_ms)}` {bar} `{core.format_ms(length_ms)}`"
        )
        if notice:
            description += f"\n\n✅ {notice}"
        if error:
            description += f"\n\n⚠️ {error}"
        color = COLOR_QUEUE if notice and not error else COLOR_BROWSE
    else:
        reason = str(status.get("reason") or "Seeking is unavailable for this source.")
        description = f"**{media_name}**\n{source_label}\n\n⚠️ {reason}"
        if error:
            description += f"\n\n{error}"
        color = COLOR_ERROR if error else COLOR_INFO

    return discord.Embed(
        title="⏱  Seek",
        description=description,
        color=color,
    ).set_footer(
        text="Go To accepts 12:30, 1:05:20, 50%, +2m, -30s, start, or end"
    )


def _parse_seek_clock(value: str) -> int:
    parts = [part.strip() for part in value.split(":")]
    if len(parts) not in {2, 3} or any(not part.isdigit() for part in parts):
        raise ValueError("Use M:SS or H:MM:SS for a timestamp.")

    numbers = [int(part) for part in parts]
    if len(numbers) == 2:
        minutes, seconds = numbers
        if seconds >= 60:
            raise ValueError("Seconds must be between 00 and 59.")
        total_seconds = minutes * 60 + seconds
    else:
        hours, minutes, seconds = numbers
        if minutes >= 60 or seconds >= 60:
            raise ValueError("Minutes and seconds must be between 00 and 59.")
        total_seconds = hours * 3600 + minutes * 60 + seconds

    return total_seconds * 1000


def _parse_seek_target(value: str, current_ms: int, length_ms: int) -> int:
    text = str(value or "").strip().lower().replace(" ", "")
    if not text:
        raise ValueError("Enter a timestamp, percentage, or relative jump.")

    if text in {"start", "beginning", "begin"}:
        return 0
    if text in {"end", "ending"}:
        return max(0, length_ms - 1000)

    percent_match = re.fullmatch(r"(\d+(?:\.\d+)?)%", text)
    if percent_match:
        percent = float(percent_match.group(1))
        if not 0 <= percent <= 100:
            raise ValueError("Percentage must be between 0% and 100%.")
        return int(length_ms * (percent / 100.0))

    relative_match = re.fullmatch(r"([+-])(\d+(?:\.\d+)?)([hms]?)", text)
    if relative_match:
        sign, amount_text, unit = relative_match.groups()
        multiplier = {"h": 3600.0, "m": 60.0, "s": 1.0, "": 1.0}[unit]
        offset_ms = int(float(amount_text) * multiplier * 1000)
        return current_ms + (offset_ms if sign == "+" else -offset_ms)

    unit_match = re.fullmatch(r"(\d+(?:\.\d+)?)([hms])", text)
    if unit_match:
        amount_text, unit = unit_match.groups()
        multiplier = {"h": 3600.0, "m": 60.0, "s": 1.0}[unit]
        return int(float(amount_text) * multiplier * 1000)

    if ":" in text:
        return _parse_seek_clock(text)

    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return int(float(text) * 1000)

    raise ValueError("Use a value like 12:30, 50%, +2m, -30s, start, or end.")


class SeekToModal(discord.ui.Modal, title="Go To Position"):
    position = discord.ui.TextInput(
        label="Position",
        placeholder="12:30, 50%, +2m, -30s, start, or end",
        min_length=1,
        max_length=20,
    )

    def __init__(self, owner_id: int) -> None:
        super().__init__()
        self.owner_id = int(owner_id)

    async def on_submit(self, inter: discord.Interaction) -> None:
        if inter.user.id != self.owner_id:
            await inter.response.send_message("Open your own Seek controller first.", ephemeral=True)
            return

        status = core.tv.get_seek_status()
        if not bool(status.get("available")):
            await inter.response.edit_message(
                embed=build_seek_embed(),
                view=SeekControlView(self.owner_id),
                attachments=[],
            )
            return

        try:
            target_ms = _parse_seek_target(
                self.position.value,
                max(0, int(status.get("current_ms") or 0)),
                max(0, int(status.get("length_ms") or 0)),
            )
        except ValueError as e:
            await inter.response.send_message(str(e), ephemeral=True)
            return

        await inter.response.defer()
        try:
            new_position = await core.tv.async_seek_to_ms(target_ms)
        except Exception as e:
            await inter.edit_original_response(
                embed=build_seek_embed(error=str(e)),
                view=SeekControlView(self.owner_id),
                attachments=[],
            )
            return

        await inter.edit_original_response(
            embed=build_seek_embed(
                notice=f"Moved to {core.format_ms(new_position)}.",
                position_override_ms=new_position,
            ),
            view=SeekControlView(self.owner_id),
            attachments=[],
        )

        if update_panel is not None:
            await update_panel()


class SeekControlView(View):
    def __init__(self, owner_id: int) -> None:
        super().__init__(timeout=180.0)
        self.owner_id = int(owner_id)

        available = bool(core.tv.get_seek_status().get("available"))
        for item in self.children:
            if isinstance(item, Button):
                item.disabled = not available

    async def interaction_check(self, inter: discord.Interaction) -> bool:
        if inter.user.id == self.owner_id:
            return True
        await inter.response.send_message("Open your own Seek controller from the TV panel.", ephemeral=True)
        return False

    async def _seek_relative(self, inter: discord.Interaction, seconds: int) -> None:
        await inter.response.defer()
        try:
            new_position = await core.tv.async_seek_relative(seconds)
            notice = f"Moved to {core.format_ms(new_position)}."
            embed = build_seek_embed(notice=notice, position_override_ms=new_position)
        except Exception as e:
            embed = build_seek_embed(error=str(e))

        refreshed_view = SeekControlView(self.owner_id)
        await inter.edit_original_response(embed=embed, view=refreshed_view, attachments=[])

        if update_panel is not None:
            await update_panel()

    @discord.ui.button(label="⏪ 1m", style=discord.ButtonStyle.secondary, custom_id="seek_minus_60", row=0)
    async def seek_minus_60(self, inter: discord.Interaction, btn: Button) -> None:
        await self._seek_relative(inter, -60)

    @discord.ui.button(label="◀ 15s", style=discord.ButtonStyle.secondary, custom_id="seek_minus_15", row=0)
    async def seek_minus_15(self, inter: discord.Interaction, btn: Button) -> None:
        await self._seek_relative(inter, -15)

    @discord.ui.button(label="🎯", style=discord.ButtonStyle.primary, custom_id="seek_go_to", row=0)
    async def seek_go_to(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_modal(SeekToModal(self.owner_id))

    @discord.ui.button(label="15s ▶", style=discord.ButtonStyle.secondary, custom_id="seek_plus_15", row=0)
    async def seek_plus_15(self, inter: discord.Interaction, btn: Button) -> None:
        await self._seek_relative(inter, 15)

    @discord.ui.button(label="1m ⏩", style=discord.ButtonStyle.secondary, custom_id="seek_plus_60", row=0)
    async def seek_plus_60(self, inter: discord.Interaction, btn: Button) -> None:
        await self._seek_relative(inter, 60)


class MainControlView(View):
    TRANSPORT_ORDER = {
        "tv_prev": 0,
        "tv_pause": 1,
        "tv_seek": 2,
        "tv_skip": 3,
        "tv_add_stream": 4,
    }

    def __init__(self) -> None:
        super().__init__(timeout=None)

        add_button = Button(
            label="➕",
            style=discord.ButtonStyle.success,
            custom_id="tv_add_stream",
            row=0,
        )
        add_button.callback = self.add_stream
        self.add_item(add_button)

        self.add_item(ShowsMenu())
        self._arrange_controls()

    def _arrange_controls(self) -> None:
        """Keep transport buttons in a natural left-to-right order."""
        self.children.sort(
            key=lambda item: (
                getattr(item, "row", None) if getattr(item, "row", None) is not None else 99,
                self.TRANSPORT_ORDER.get(getattr(item, "custom_id", None), 99),
            )
        )

    def sync_state(self) -> "MainControlView":
        is_stream = core.tv.current_media_kind == core.MEDIA_KIND_STREAM

        for item in self.children:
            cid = getattr(item, "custom_id", None)

            if cid == "tv_prev":
                item.label = "⏹" if is_stream and not core.tv.current_online_episode else "⏮"
                item.style = discord.ButtonStyle.danger if is_stream and not core.tv.current_online_episode else discord.ButtonStyle.secondary
                item.disabled = not bool(core.tv.current_show)

            elif cid == "tv_seek":
                item.label = "⏱"
                item.style = discord.ButtonStyle.secondary
                item.disabled = not core.tv.current_show or core.tv.is_current_youtube_live()

            elif cid == "tv_pause":
                if core.tv.is_paused():
                    item.label = "▶"
                    item.style = discord.ButtonStyle.success
                else:
                    item.label = "⏸"
                    item.style = discord.ButtonStyle.primary
                item.disabled = not bool(core.tv.current_show)

            elif cid == "tv_skip":
                item.label = "⏭"
                item.style = discord.ButtonStyle.success if is_stream else discord.ButtonStyle.secondary
                item.disabled = (not bool(core.tv.current_show)) or (is_stream and STREAM_SKIP_IN_PROGRESS)

            elif cid == "tv_add_stream":
                item.label = "➕"
                item.style = discord.ButtonStyle.success
                item.disabled = False

            elif cid == "shows_menu":
                item.options = _shows_menu_options()

        self._arrange_controls()
        return self


    async def add_stream(self, inter: discord.Interaction) -> None:
        if not await ensure_live_panel(inter):
            return

        if getattr(core.tv, "current_media_kind", None) == getattr(core, "MEDIA_KIND_STREAM", "stream"):
            await _send_self_deleting_ephemeral(
                inter,
                embed=discord.Embed(
                    title="➕  Add Stream",
                    description="Choose where this stream should go: play now, play next, or add it to the end of the queue.",
                    color=COLOR_INFO,
                ),
                view=StreamAddChoiceView(),
            )
            return

        await inter.response.send_modal(StreamSubmitModal(force_queue=False))

    @discord.ui.button(
        label="⏮",
        style=discord.ButtonStyle.secondary,
        custom_id="tv_prev",
        row=0,
    )
    async def prev_ep(self, inter: discord.Interaction, btn: Button) -> None:
        if not await ensure_live_panel(inter):
            return

        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return

        if core.tv.current_online_episode:
            await _defer_component_interaction_safely(inter, "online previous")
            await core.tv.advance_online_episode(-1)
            if update_panel is not None:
                await update_panel()
            return

        if core.tv.current_media_kind == core.MEDIA_KIND_STREAM:
            stopping_show = core.tv.gf3_session
            replay = core.tv.gf2_replay
            playback_token = core.tv._playback_token
            if not await _defer_component_interaction_safely(inter, "stream stop"):
                return

            if stopping_show is not None:
                await core.tv.finish_gf3(stopping_show, save=True)
            else:
                if replay is not None and core.tv.gf2_replay is replay:
                    playback_token = core.tv._playback_token
                await core.tv.stop_stream_and_resume_local(expected_token=playback_token)

            if update_panel is not None:
                await update_panel()

            await inter.edit_original_response(
                embed=main_panel_embed_or_none(),
                view=MainControlView().sync_state(),
                attachments=[],
            )
            return

        if core.tv.current_index == 0:
            await inter.response.send_message("Already on episode 1.", ephemeral=True)
            return

        # libVLC media-list navigation can block for a long time on a bad/stale
        # mount or while VLC tears down the previous item. Never run that native
        # call on Discord's asyncio loop or heartbeats will stall.
        if not await _defer_component_interaction_safely(inter, "local previous"):
            return

        async with core.player_lock:
            await asyncio.to_thread(core.tv.prev_episode)

        await asyncio.sleep(core.PANEL_REFRESH_DELAY)
        core.log_history(
            core.tv.current_show,
            core.tv.get_current_ep_name() or "",
            core.tv.current_index,
            "prev",
            user=inter.user.display_name,
        )
        await inter.edit_original_response(embed=main_panel_embed_or_none(), view=self.sync_state())

    @discord.ui.button(
        label="⏸",
        style=discord.ButtonStyle.primary,
        custom_id="tv_pause",
        row=0,
    )
    async def pause_play(self, inter: discord.Interaction, btn: Button) -> None:
        if not await ensure_live_panel(inter):
            return

        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return

        if not await _defer_component_interaction_safely(inter, "play/pause"):
            return

        core.log.info("Play/pause requested")
        async with core.player_lock:
            await asyncio.to_thread(core.tv.toggle_pause)
        core.log.info("Play/pause completed")

        await inter.edit_original_response(embed=main_panel_embed_or_none(), view=self.sync_state())

    @discord.ui.button(
        label="⏱",
        style=discord.ButtonStyle.secondary,
        custom_id="tv_seek",
        row=0,
    )
    async def seek(self, inter: discord.Interaction, btn: Button) -> None:
        if not await ensure_live_panel(inter):
            return

        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return

        await inter.response.send_message(
            embed=build_seek_embed(),
            view=SeekControlView(inter.user.id),
            ephemeral=True,
        )

    @discord.ui.button(
        label="⏭",
        style=discord.ButtonStyle.secondary,
        custom_id="tv_skip",
        row=0,
    )
    async def next_ep(self, inter: discord.Interaction, btn: Button) -> None:
        global STREAM_SKIP_IN_PROGRESS

        if not await ensure_live_panel(inter):
            return

        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return

        if session := core.tv.gf3_session:
            token = session.playback
            if await _defer_component_interaction_safely(inter, "Goonflix next episode"):
                await core.tv.advance_gf3_episode(session, token)
            return

        if core.tv.current_online_episode:
            await _defer_component_interaction_safely(inter, "online next")
            await core.tv.advance_online_episode(1)
            if update_panel is not None:
                await update_panel()
            return

        if core.tv.current_media_kind == core.MEDIA_KIND_STREAM:
            if STREAM_SKIP_IN_PROGRESS:
                await inter.response.send_message("Skip is already in progress.", ephemeral=True)
                return

            # Acknowledge the Next click before any playlist buffering, yt-dlp,
            # VLC stop/start, or panel throttling can take longer than Discord's
            # short interaction window. The real panel is refreshed through
            # update_panel(), not through the interaction token.
            playback_token = core.tv._playback_token
            replay = core.tv.gf2_replay
            if not await _defer_component_interaction_safely(inter, "stream next"):
                return
            if STREAM_SKIP_IN_PROGRESS:
                return

            STREAM_SKIP_IN_PROGRESS = True
            core.log.info("Stream next requested")
            try:
                if replay is not None and core.tv.gf2_replay is replay:
                    playback_token = core.tv._playback_token
                await core.tv.skip_stream_to_next_queued(expected_token=playback_token)
            finally:
                STREAM_SKIP_IN_PROGRESS = False
                core.log.info("Stream next finished")

            if update_panel is not None:
                await update_panel()

            return

        # Acknowledge local navigation before touching libVLC.
        # play_item_at_index() is a native blocking call and can hang for minutes
        # (for example on a stale network-backed file). Running it directly here
        # blocks Discord heartbeats and makes the whole bot appear disconnected.
        if not await _defer_component_interaction_safely(inter, "local next"):
            return

        if core.tv.shuffle_mode == core.SHUFFLE_EPISODES:
            async with core.player_lock:
                episodes = core.get_shows().get(core.tv.current_show or "", core.tv.episodes)
                ep_index = core.tv.pick_random_episode_in_current_show()
                await asyncio.to_thread(
                    core.tv.load_show,
                    core.tv.current_show,
                    episodes,
                    ep_index,
                )
                core.log_history(
                    core.tv.current_show,
                    episodes[ep_index].stem,
                    ep_index,
                    "auto:shuffle",
                    user=inter.user.display_name,
                )
        elif core.tv.shuffle_mode == core.SHUFFLE_SHOWS:
            async with core.player_lock:
                show_name = core.tv.pick_shuffle_show()
                if show_name:
                    episodes = core.get_shows()[show_name]
                    ep_index = random.randint(0, len(episodes) - 1)
                    await asyncio.to_thread(core.tv.load_show, show_name, episodes, ep_index)
                    core.log_history(
                        show_name,
                        episodes[ep_index].stem,
                        ep_index,
                        "auto:shuffle",
                        user=inter.user.display_name,
                    )
        else:
            async with core.player_lock:
                await asyncio.to_thread(core.tv.next_episode)
            await asyncio.sleep(core.PANEL_REFRESH_DELAY)
            core.log_history(
                core.tv.current_show,
                core.tv.get_current_ep_name() or "",
                core.tv.current_index,
                "skipped",
                user=inter.user.display_name,
            )

        await inter.edit_original_response(embed=main_panel_embed_or_none(), view=self.sync_state())


class OnlineShowBrowserView(View):
    """Cached online catalog browser. Dropdown values are stable episode IDs."""
    def __init__(self, season=None, page=0, *, queue_mode=False, return_page=0, season_page=0):
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.season = season
        self.queue_mode = queue_mode
        self.return_page = return_page
        self.season_page = season_page
        episodes = online_catalog.catalog.episodes()
        self.rows = sorted({ep["season"] for ep in episodes}) if season is None else [ep for ep in episodes if ep["season"] == season]
        self.page = max(0, min(page, max(0, (len(self.rows) - 1) // 25)))
        self.visible = self.rows[self.page * 25:(self.page + 1) * 25]
        options = []
        for row in self.visible:
            if season is None:
                subset = [ep for ep in episodes if ep["season"] == row]
                available = sum(bool(ep.get("url")) for ep in subset)
                options.append(discord.SelectOption(label=f"Season {row:02d}", value=str(row), description=f"{available}/{len(subset)} available on YouTube"))
            elif row.get("url"):
                options.append(discord.SelectOption(label=f"S{row['season']:02d}E{row['number']:02d} · {row['title']}"[:100], value=row["id"], description="Add to queue" if queue_mode else "Play from YouTube"))
        if options:
            selector = Select(placeholder="Choose a season…" if season is None else "Choose an episode…", options=options, row=0)
            selector.callback = self._select
            self.selector = selector
            self.add_item(selector)
        back = Button(label="🔙 Shows" if season is None else "🔙 Seasons", row=1)
        back.callback = self._back
        self.add_item(back)
        for label, destination in (("⬅", self.page - 1), ("➡", self.page + 1)):
            if 0 <= destination <= (len(self.rows) - 1) // 25:
                button = Button(label=label, row=1)
                button.callback = self._page_callback(destination)
                self.add_item(button)

    def embed(self):
        lines = []
        episodes = online_catalog.catalog.episodes()
        if self.season is None:
            for season in self.visible:
                subset = [ep for ep in episodes if ep["season"] == season]
                lines.append(f"**Season {season:02d}** · {sum(bool(ep.get('url')) for ep in subset)}/{len(subset)} available")
            title = f"{online_catalog.SHOW_NAME} · YouTube · Seasons"
        else:
            for ep in self.visible:
                status = "YouTube" if ep.get("url") else "Unavailable on YouTube"
                marker = "▶ " if core.tv.current_online_episode and core.tv.current_online_episode.get("episode_id") == ep["id"] else ""
                lines.append(f"`S{ep['season']:02d}E{ep['number']:02d}` {marker}**{ep['title'][:65]}** · {status}")
            if not any(ep.get("url") for ep in self.visible):
                lines.append("\nNo playable YouTube episodes on this page.")
            title = f"{online_catalog.SHOW_NAME} · Season {self.season:02d}"
        embed = discord.Embed(title=title, url="https://www.tvmaze.com/shows/253/hells-kitchen", description="\n".join(lines)[:4096] or "No aired episodes yet.", color=COLOR_QUEUE if self.queue_mode else COLOR_BROWSE)
        embed.set_footer(text=f"Page {self.page + 1}/{max(1, (len(self.rows) + 24) // 25)} · Episode data: TVmaze (CC BY-SA)")
        return embed

    async def _show(self, inter, view):
        await _edit_component_message_safely(inter, action_name="online browser", embed=view.embed(), view=view, attachments=[])

    async def _select(self, inter):
        if not await _defer_component_interaction_safely(inter, "online episode select"):
            return
        value = self.selector.values[0]
        if self.season is None:
            await self._show(inter, OnlineShowBrowserView(int(value), queue_mode=self.queue_mode, return_page=self.return_page, season_page=self.page))
            return
        # Never use a stale snapshot's URL: refreshes may remove/change mappings.
        try:
            if self.queue_mode:
                core.queue_online_episode(value, inter.user.display_name)
                title, message = "Added to Queue", "Episode will play from YouTube when its turn arrives."
            else:
                played = await core.tv.play_online_episode(online_catalog.catalog.context(value), user=inter.user.display_name)
                title = "Playing from YouTube" if played else "Selection Replaced"
                message = online_catalog.display(online_catalog.catalog.get(value)) if played else "Another selection replaced this playback request."
        except Exception as exc:
            title, message = "YouTube Episode Unavailable", str(exc)[:1500]
        await _edit_component_message_safely(inter, action_name="online episode result", embed=discord.Embed(title=title, description=message, color=COLOR_INFO), view=self, attachments=[])
        if update_panel is not None:
            await update_panel()

    def _page_callback(self, page):
        async def callback(inter):
            if await _defer_component_interaction_safely(inter, "online browser page"):
                await self._show(inter, OnlineShowBrowserView(self.season, page, queue_mode=self.queue_mode, return_page=self.return_page, season_page=self.season_page))
        return callback

    async def _back(self, inter):
        if not await _defer_component_interaction_safely(inter, "online browser back"):
            return
        if self.season is not None:
            await self._show(inter, OnlineShowBrowserView(page=self.season_page, queue_mode=self.queue_mode, return_page=self.return_page))
        else:
            shows = core.get_browse_shows()
            page = min(self.return_page, max(0, (len(shows) - 1) // core.SHOWS_PER_PAGE))
            await _edit_component_message_safely(inter, action_name="online back to shows", embed=show_browser_embed(shows, page, self.queue_mode), view=ShowBrowserView(shows, page, self.queue_mode), attachments=[])


def show_browser_embed(
    shows: dict[str, List[Path]],
    page: int,
    queue_mode: bool = False,
) -> discord.Embed:
    names = list(shows.keys())
    total_pg = max(1, (len(names) + core.SHOWS_PER_PAGE - 1) // core.SHOWS_PER_PAGE)
    start = page * core.SHOWS_PER_PAGE
    end = min(start + core.SHOWS_PER_PAGE, len(names))

    lines = []
    for i, show_name in enumerate(names[start:end], start=1):
        ep_count = len(shows[show_name])
        source_note = " · YouTube" if show_name == online_catalog.SHOW_NAME else ""
        marker = "▶ " if core.tv.current_show == show_name and not queue_mode else ""
        lines.append(f"`{i:>2}.` {marker}**{show_name}**  ·  {ep_count} ep{source_note}")

    prefix = "📑" if queue_mode else "📺"
    title = f"{prefix}  Show Browser  ·  Page {page + 1} of {total_pg}"
    footer = (
        f"{len(names)} shows in library — select a show below to add to queue"
        if queue_mode else
        f"{len(names)} shows in library — select a show below to browse episodes"
    )

    e = discord.Embed(
        title=title,
        description="\n".join(lines) if lines else "No shows found.",
        color=COLOR_QUEUE if queue_mode else COLOR_BROWSE,
    )
    if core.tv.current_show and not queue_mode:
        footer += "  ·  ▶ = current show"
    e.set_footer(text=footer)
    return e


class ShowSelect(Select):
    def __init__(self, shows: dict[str, List[Path]], page: int, queue_mode: bool = False) -> None:
        self.shows = shows
        self.page = page
        self.queue_mode = queue_mode

        names = list(shows.keys())
        start = page * core.SHOWS_PER_PAGE
        end = min(start + core.SHOWS_PER_PAGE, len(names))
        page_names = names[start:end]

        options = []
        for show_name in page_names[:25]:
            ep_count = len(shows[show_name])
            desc = f"{ep_count} episode{'s' if ep_count != 1 else ''}"
            if show_name == online_catalog.SHOW_NAME:
                desc = f"YouTube · {sum(bool(e.get('url')) for e in shows[show_name])}/{ep_count} available"
            if core.tv.current_show == show_name and not queue_mode:
                desc = f"Current show · {desc}"
            options.append(
                discord.SelectOption(
                    label=show_name[:100],
                    value=show_name,
                    description=desc[:100],
                    emoji="📑" if queue_mode else "📺",
                )
            )

        placeholder = "Choose a show to add to queue..." if queue_mode else "Choose a show to browse..."
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, inter: discord.Interaction) -> None:
        show_name = self.values[0]
        if not await _defer_component_interaction_safely(inter, "show browser select"):
            return

        await _edit_component_message_safely(
            inter,
            action_name="show browser loading",
            embed=discord.Embed(
                title="⏳  Opening Show",
                description=f"Loading **{show_name}** from the cached library...",
                color=COLOR_INFO,
            ),
            view=View(),
            attachments=[],
        )

        if show_name == online_catalog.SHOW_NAME:
            browser = OnlineShowBrowserView(queue_mode=self.queue_mode, return_page=self.page)
            await _edit_component_message_safely(inter, action_name="online show", embed=browser.embed(), view=browser, attachments=[])
            return

        def _load_show_browser_data() -> tuple[dict[str, List[Path]], List[core.SeasonEntry], List[Path]]:
            shows_local = core.get_browse_shows()
            seasons_local, root_episodes_local = core.get_show_seasons(show_name)
            return shows_local, seasons_local, root_episodes_local

        shows, seasons, root_episodes = await asyncio.to_thread(_load_show_browser_data)

        if show_name not in shows:
            await _edit_component_message_safely(
                inter,
                action_name="show browser missing show",
                embed=discord.Embed(
                    title="⚠️  Show Not Found",
                    description=f"**{show_name}** is no longer in the library. Open Shows again after the refresh finishes.",
                    color=COLOR_ERROR,
                ),
                view=View(),
                attachments=[],
            )
            return

        if seasons:
            embed = season_browser_embed(
                show_name,
                seasons,
                root_episodes,
                queue_mode=self.queue_mode,
            )
            view = SeasonBrowserView(
                show_name,
                seasons,
                root_episodes,
                queue_mode=self.queue_mode,
                return_page=self.page,
            )
        else:
            episodes = shows[show_name]
            embed = episode_browser_embed(
                show_name,
                episodes,
                0,
                queue_mode=self.queue_mode,
            )
            view = EpisodeBrowserView(
                show_name,
                episodes,
                0,
                queue_mode=self.queue_mode,
                return_page=self.page,
            )

        await _edit_component_message_safely(
            inter,
            action_name="show browser select",
            embed=embed,
            view=view,
            attachments=[],
        )


def _find_previous_local_episode() -> Optional[tuple[str, Path]]:
    shows = core.get_shows()
    active = core.tv.get_started_local_episode()
    reference = active or core.tv.last_local_episode
    if reference:
        show, path = reference
        path = Path(path)
        if path in shows.get(show, ()):
            return show, path
        return None

    # Older state files have no last-episode pointer. Use an unambiguous
    # episode stem from history rather than a possibly reordered index.
    for entry in reversed(_load_history_entries()):
        if _history_entry_stream_url(entry) or entry.get("online_episode"):
            continue
        show = _history_entry_show_name(entry)
        if show == online_catalog.SHOW_NAME or show.startswith("Stream · "):
            continue
        episodes = shows.get(show, [])
        stem = _history_entry_episode_name(entry)
        matching = [episode for episode in episodes if episode.stem == stem]
        if len(matching) == 1:
            return show, matching[0]
        return None
    return None


class ShowBrowserView(View):
    def __init__(self, shows: dict[str, List[Path]], page: int = 0, queue_mode: bool = False) -> None:
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.shows = shows
        self.page = page
        self.queue_mode = queue_mode

        if shows:
            self.add_item(ShowSelect(shows, page, queue_mode=queue_mode))

        names = list(shows.keys())
        total_pg = max(1, (len(names) + core.SHOWS_PER_PAGE - 1) // core.SHOWS_PER_PAGE)

        nav_row = 1
        for label, destination in (("⬅", page - 1), ("➡", page + 1)):
            arrow = Button(
                label=label,
                style=discord.ButtonStyle.secondary,
                row=nav_row,
                disabled=not 0 <= destination < total_pg,
            )
            if not arrow.disabled:
                arrow.callback = self._make_page_cb(destination)
            self.add_item(arrow)

        if not queue_mode:
            suggestions_btn = Button(label="Sugg", style=discord.ButtonStyle.secondary, row=nav_row)
            suggestions_btn.callback = self._open_suggestions
            self.add_item(suggestions_btn)

            previous_btn = Button(label="Previous", style=discord.ButtonStyle.secondary, row=nav_row)
            previous_btn.callback = self._open_previous
            self.add_item(previous_btn)
        else:
            add_stream_btn = Button(label="➕ Add Stream", style=discord.ButtonStyle.primary, row=nav_row)
            add_stream_btn.callback = self._open_add_stream
            self.add_item(add_stream_btn)

    async def _open_previous(self, inter: discord.Interaction) -> None:
        if not await _defer_component_interaction_safely(inter, "previous local episode"):
            return

        destination = await asyncio.to_thread(_find_previous_local_episode)
        if destination is None:
            await inter.followup.send("Your last local episode is unavailable in the library.", ephemeral=True)
            return

        show_name, episode = destination
        seasons, root_episodes = core.get_show_seasons(show_name)
        context = (seasons, root_episodes) if seasons else None
        episodes, season_page = root_episodes, 0
        for index, (_, season_episodes) in enumerate(seasons, start=bool(root_episodes)):
            if episode in season_episodes:
                episodes, season_page = season_episodes, index // 25
                break
        if episode not in episodes:
            await inter.followup.send("Your last local episode is unavailable in the library.", ephemeral=True)
            return

        page = episodes.index(episode) // core.EPISODES_PER_PAGE
        await _edit_component_message_safely(
            inter,
            action_name="previous local episode",
            embed=episode_browser_embed(show_name, episodes, page, previous_episode=episode),
            view=EpisodeBrowserView(
                show_name, episodes, page, season_context=context,
                return_page=self.page, season_page=season_page, previous_episode=episode,
            ),
            attachments=[],
        )

    def _make_page_cb(self, new_page: int):
        async def cb(inter: discord.Interaction) -> None:
            if not await _defer_component_interaction_safely(inter, "show browser page"):
                return
            shows = core.get_browse_shows()
            await _edit_component_message_safely(
                inter,
                action_name="show browser page",
                embed=show_browser_embed(shows, new_page, queue_mode=self.queue_mode),
                view=ShowBrowserView(shows, new_page, queue_mode=self.queue_mode),
                attachments=[],
            )
        return cb

    async def _open_suggestions(self, inter: discord.Interaction) -> None:
        if not await _defer_component_interaction_safely(inter, "open suggestions"):
            return
        await _edit_component_message_safely(
            inter,
            action_name="open suggestions",
            embed=core.build_suggestions_embed(),
            view=SuggestionsView(),
            attachments=[],
        )

    async def _open_add_stream(self, inter: discord.Interaction) -> None:
        # Match the normal Play Stream behavior here. If a show is playing,
        # the first submitted stream/playlist item should start immediately
        # and only the remaining playlist items should enter the rolling queue.
        # If a stream is already active, StreamSubmitModal will safely queue it.
        await inter.response.send_modal(
            StreamSubmitModal(force_queue=False, close_source_on_submit=True, source_message=inter.message)
        )


def season_browser_embed(
    show_name: str,
    seasons: List[core.SeasonEntry],
    root_episodes: List[Path],
    queue_mode: bool = False,
    page: int = 0,
) -> discord.Embed:
    lines = []
    if root_episodes:
        lines.append(f"📄 **Loose Episodes** — {len(root_episodes)} ep")
    for folder_name, eps in seasons:
        lines.append(f"📁 **{folder_name}** — {len(eps)} ep")

    lines = lines[page * 25:(page + 1) * 25]
    title = (
        f"📑  {show_name}  ·  Select Season to Queue"
        if queue_mode else
        f"📺  {show_name}  ·  Select Season"
    )

    return discord.Embed(
        title=title,
        description="\n".join(lines) if lines else "No seasons found.",
        color=COLOR_QUEUE if queue_mode else COLOR_BROWSE,
    ).set_footer(text="Select a season below to view its episodes")


class SeasonSelect(Select):
    def __init__(
        self,
        show_name: str,
        seasons: List[core.SeasonEntry],
        root_episodes: List[Path],
        queue_mode: bool = False,
        return_page: int = 0,
        page: int = 0,
    ) -> None:
        self.show_name = show_name
        self.seasons = seasons
        self.root_episodes = root_episodes
        self.queue_mode = queue_mode
        self.return_page = return_page
        self.page = page

        options: List[discord.SelectOption] = []

        if root_episodes:
            options.append(
                discord.SelectOption(
                    label="Loose Episodes",
                    value="root",
                    description=f"{len(root_episodes)} episode{'s' if len(root_episodes) != 1 else ''}",
                    emoji="📄",
                )
            )

        for idx, (folder_name, eps) in enumerate(seasons):
            options.append(
                discord.SelectOption(
                    label=folder_name[:100],
                    value=f"season:{idx}",
                    description=f"{len(eps)} episode{'s' if len(eps) != 1 else ''}",
                    emoji="📁",
                )
            )

        placeholder = "Choose a season..." if not queue_mode else "Choose a season to queue from..."
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options[page * 25:(page + 1) * 25],
            row=0,
        )

    async def callback(self, inter: discord.Interaction) -> None:
        if not await _defer_component_interaction_safely(inter, "season select"):
            return

        value = self.values[0]

        if value == "root":
            episodes = self.root_episodes
        else:
            idx = int(value.split(":", 1)[1])
            episodes = self.seasons[idx][1]

        embed = episode_browser_embed(self.show_name, episodes, 0, queue_mode=self.queue_mode)
        view = EpisodeBrowserView(
            self.show_name,
            episodes,
            0,
            season_context=(self.seasons, self.root_episodes),
            season_page=self.page,
            queue_mode=self.queue_mode,
            return_page=self.return_page,
        )

        await _edit_component_message_safely(
            inter,
            action_name="season select",
            embed=embed,
            view=view,
            attachments=[],
        )


def _add_show_resume_button(view: View, show_name: str) -> None:
    episodes = core.get_shows().get(show_name, [])
    if core.get_show_bookmark(show_name, episodes) is None:
        return

    async def resume(inter: discord.Interaction) -> None:
        if not await _defer_component_interaction_safely(inter, "resume show"):
            return

        async with core.player_lock:
            episodes = core.get_shows().get(show_name, [])
            bookmark = core.get_show_bookmark(show_name, episodes)
            if bookmark is None:
                notice = "The saved episode is no longer available in Open Shows."
            else:
                index, position_ms = bookmark
                if core.tv.load_show(show_name, episodes, start_index=index):
                    core.tv.restore_position(position_ms, bookmark=True)
                    notice = None
                else:
                    notice = "The saved episode could not be started."

        if notice is not None:
            await inter.followup.send(notice, ephemeral=True)
            return

        episode_name = episodes[index].stem
        core.log_history(show_name, episode_name, index, "resumed", user=inter.user.display_name)
        await _edit_component_message_safely(
            inter,
            action_name="resume show",
            embed=discord.Embed(
                title="▶  Resuming Show",
                description=f"**{show_name}**\nEp {index + 1}: {episode_name}\nSaved position {core.format_ms(position_ms)}",
                color=COLOR_QUEUE,
            ),
            view=View(),
            attachments=[],
        )
        if get_tv_channel is not None and repost_panel is not None:
            channel = await get_tv_channel()
            await repost_panel(channel)

    button = Button(label="Resume from Last", style=discord.ButtonStyle.primary, row=1)
    button.callback = resume
    view.add_item(button)


class SeasonBrowserView(View):
    def __init__(
        self,
        show_name: str,
        seasons: List[core.SeasonEntry],
        root_episodes: List[Path],
        queue_mode: bool = False,
        return_page: int = 0,
        page: int = 0,
    ) -> None:
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.show_name = show_name
        self.seasons = seasons
        self.root_episodes = root_episodes
        self.queue_mode = queue_mode
        self.return_page = return_page
        self.page = page

        self.add_item(
            SeasonSelect(
                show_name,
                seasons,
                root_episodes,
                queue_mode=queue_mode,
                return_page=return_page,
                page=page,
            )
        )

        back = Button(label="🔙 Shows", style=discord.ButtonStyle.secondary, row=1)
        back.callback = self._back_to_shows
        self.add_item(back)
        if not queue_mode:
            _add_show_resume_button(self, show_name)
        count = len(seasons) + bool(root_episodes)
        for label, destination in (("⬅", page - 1), ("➡", page + 1)):
            if 0 <= destination <= (count - 1) // 25:
                button = Button(label=label, row=1)
                button.callback = self._page_callback(destination)
                self.add_item(button)

    def _page_callback(self, page):
        async def callback(inter):
            if not await _defer_component_interaction_safely(inter, "season browser page"):
                return
            await _edit_component_message_safely(
                inter, action_name="season browser page",
                embed=season_browser_embed(self.show_name, self.seasons, self.root_episodes, self.queue_mode, page),
                view=SeasonBrowserView(self.show_name, self.seasons, self.root_episodes, self.queue_mode, self.return_page, page),
                attachments=[],
            )
        return callback

    async def _back_to_shows(self, inter: discord.Interaction) -> None:
        if not await _defer_component_interaction_safely(inter, "back to shows"):
            return
        shows = core.get_browse_shows()
        await _edit_component_message_safely(
            inter,
            action_name="back to shows",
            embed=show_browser_embed(shows, self.return_page, queue_mode=self.queue_mode),
            view=ShowBrowserView(shows, self.return_page, queue_mode=self.queue_mode),
            attachments=[],
        )


_SeasonContext = Optional[Tuple[List[core.SeasonEntry], List[Path]]]


def _parse_episode_display_name(ep_name: str) -> tuple[str, str]:
    name = ep_name.strip()
    lower = name.lower()

    season_num: Optional[int] = None
    episode_num: Optional[int] = None

    if "season " in lower and " episode " in lower:
        try:
            s_part = lower.split("season ", 1)[1]
            season_num = int(s_part.split(" ", 1)[0])
            e_part = lower.split("episode ", 1)[1]
            episode_num = int(e_part.split(" ", 1)[0])
        except Exception:
            season_num = None
            episode_num = None

    pretty_prefix = ""
    remaining = name

    if season_num is not None and episode_num is not None:
        s_marker = f"Season {season_num:02d}"
        e_marker = f"Episode {episode_num:02d}"
        pretty_prefix = f"S{season_num:02d}E{episode_num:02d}"

        if s_marker in remaining and e_marker in remaining:
            remaining = remaining.replace(s_marker, "", 1).strip()
            remaining = remaining.replace(e_marker, "", 1).strip()

        remaining = remaining.lstrip(" -–—")

    if not remaining:
        remaining = name

    return pretty_prefix, remaining


def episode_browser_embed(
    show_name: str,
    episodes: List[Path],
    page: int,
    queue_mode: bool = False,
    previous_episode: Optional[Path] = None,
) -> discord.Embed:
    total_pg = max(1, (len(episodes) + core.EPISODES_PER_PAGE - 1) // core.EPISODES_PER_PAGE)
    start = page * core.EPISODES_PER_PAGE
    end = min(start + core.EPISODES_PER_PAGE, len(episodes))
    current_index = core.tv.get_current_ep_index() if core.tv.current_show == show_name else -1
    current_episode = core.tv.episodes[current_index] if 0 <= current_index < len(core.tv.episodes) else None

    lines = []
    current_season_header: Optional[str] = None

    for i, ep in enumerate(episodes[start:end]):
        abs_i = start + i
        marker = "▶ " if ep == current_episode and not queue_mode else ""
        pretty_code, pretty_title = _parse_episode_display_name(ep.stem)

        season_header = None
        if pretty_code.startswith("S") and "E" in pretty_code:
            season_header = pretty_code.split("E", 1)[0]

        if season_header and season_header != current_season_header:
            current_season_header = season_header
            lines.append(f"\n**{season_header}**")

        number_label = pretty_code if pretty_code else f"Ep {abs_i + 1}"
        previous_label = "  ·  **Last watched**" if ep == previous_episode else ""
        lines.append(f"`{number_label}` {marker}{pretty_title[:75]}{previous_label}")

    prefix = "📑" if queue_mode else "📺"
    e = discord.Embed(
        title=f"{prefix}  {show_name}  ·  Page {page + 1} of {total_pg}",
        description="\n".join(lines).strip() if lines else "No episodes found.",
        color=COLOR_QUEUE if queue_mode else COLOR_BROWSE,
    )

    footer = (
        f"{len(episodes)} episodes total — select an episode below to add to queue"
        if queue_mode else
        f"{len(episodes)} episodes total — select an episode below to play"
    )
    if current_episode in episodes and not queue_mode:
        footer += "  ·  ▶ = now playing"
    e.set_footer(text=footer)
    return e


class EpisodeSelect(Select):
    def __init__(
        self,
        show_name: str,
        episodes: List[Path],
        page: int = 0,
        queue_mode: bool = False,
        return_page: int = 0,
    ) -> None:
        self.show_name = show_name
        self.episodes = episodes
        self.page = page
        self.queue_mode = queue_mode
        self.return_page = return_page

        start = page * core.EPISODES_PER_PAGE
        end = min(start + core.EPISODES_PER_PAGE, len(episodes))
        current_ep = core.tv.get_current_ep_index() if core.tv.current_show == show_name else -1

        options: List[discord.SelectOption] = []

        for i, ep in enumerate(episodes[start:end]):
            abs_i = start + i
            pretty_code, pretty_title = _parse_episode_display_name(ep.stem)
            label = (f"{pretty_code} - {pretty_title}" if pretty_code else pretty_title)[:100]
            desc = f"Episode {abs_i + 1}"
            if abs_i == current_ep and not queue_mode:
                desc = f"Now playing · {desc}"
            options.append(
                discord.SelectOption(
                    label=label,
                    value=str(abs_i),
                    description=desc[:100],
                    emoji="📑" if queue_mode else ("▶" if abs_i == current_ep and not queue_mode else "🎬"),
                )
            )

        placeholder = "Choose an episode to add to queue..." if queue_mode else "Choose an episode to play..."
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, inter: discord.Interaction) -> None:
        if not await _defer_component_interaction_safely(inter, "episode select"):
            return

        local_ep_index = int(self.values[0])
        selected_episode = self.episodes[local_ep_index]
        ep_name = selected_episode.stem

        full_show_episodes = core.get_shows().get(self.show_name, self.episodes)
        full_ep_index = core.get_show_episode_index(self.show_name, selected_episode)
        if full_ep_index < 0:
            full_ep_index = local_ep_index

        if self.queue_mode:
            core.add_to_queue(
                self.show_name,
                full_ep_index,
                ep_name,
                inter.user.display_name,
            )
            await _edit_component_message_safely(
                inter,
                action_name="queue episode select",
                embed=discord.Embed(
                    title="📑  Added to Queue",
                    description=(
                        f"**{self.show_name}**\n"
                        f"Ep {full_ep_index + 1}: {ep_name}\n\n"
                        f"Queue size: **{len(core.play_queue)}**"
                    ),
                    color=COLOR_QUEUE,
                ),
                view=View(),
                attachments=[],
            )
            return

        async with core.player_lock:
            core.tv.load_show(self.show_name, full_show_episodes, start_index=full_ep_index)

        core.log_history(
            self.show_name,
            ep_name,
            full_ep_index,
            "selected",
            user=inter.user.display_name,
        )

        await _edit_component_message_safely(
            inter,
            action_name="episode select",
            embed=discord.Embed(
                title="▶  Now Playing",
                description=(
                    f"**{self.show_name}**\n"
                    f"Ep {full_ep_index + 1}: {ep_name}"
                ),
                color=COLOR_QUEUE,
            ),
            view=View(),
            attachments=[],
        )

        if get_tv_channel is not None and repost_panel is not None:
            channel = await get_tv_channel()
            await repost_panel(channel)


class EpisodeBrowserView(View):
    def __init__(
        self,
        show_name: str,
        episodes: List[Path],
        page: int = 0,
        season_context: _SeasonContext = None,
        queue_mode: bool = False,
        return_page: int = 0,
        season_page: int = 0,
        previous_episode: Optional[Path] = None,
    ) -> None:
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.show_name = show_name
        self.episodes = episodes
        self.page = page
        self.season_context = season_context
        self.queue_mode = queue_mode
        self.return_page = return_page
        self.season_page = season_page
        self.previous_episode = previous_episode

        if episodes:
            self.add_item(
                EpisodeSelect(
                    show_name,
                    episodes,
                    page,
                    queue_mode=queue_mode,
                    return_page=return_page,
                )
            )

        start = page * core.EPISODES_PER_PAGE
        end = min(start + core.EPISODES_PER_PAGE, len(episodes))
        nav_row = 1

        if season_context is not None:
            back_btn = Button(label="🔙 Seasons", style=discord.ButtonStyle.secondary, row=nav_row)
            back_btn.callback = self._back_to_seasons
            self.add_item(back_btn)
        else:
            back_btn = Button(label="🔙 Shows", style=discord.ButtonStyle.secondary, row=nav_row)
            back_btn.callback = self._back_to_shows
            self.add_item(back_btn)
            if not queue_mode:
                _add_show_resume_button(self, show_name)

        if page > 0:
            prev_btn = Button(label="⬅", style=discord.ButtonStyle.secondary, row=nav_row)
            prev_btn.callback = self._make_page_cb(page - 1)
            self.add_item(prev_btn)

        if end < len(episodes):
            next_btn = Button(label="➡", style=discord.ButtonStyle.secondary, row=nav_row)
            next_btn.callback = self._make_page_cb(page + 1)
            self.add_item(next_btn)

    def _make_page_cb(self, new_page: int):
        show_name = self.show_name
        episodes = self.episodes
        season_context = self.season_context
        queue_mode = self.queue_mode
        return_page = self.return_page

        async def cb(inter: discord.Interaction) -> None:
            if not await _defer_component_interaction_safely(inter, "episode browser page"):
                return
            embed = episode_browser_embed(
                show_name, episodes, new_page, queue_mode=queue_mode, previous_episode=self.previous_episode,
            )
            view = EpisodeBrowserView(
                show_name,
                episodes,
                new_page,
                season_context=season_context,
                queue_mode=queue_mode,
                return_page=return_page,
                season_page=self.season_page,
                previous_episode=self.previous_episode,
            )
            await _edit_component_message_safely(
                inter,
                action_name="episode browser page",
                embed=embed,
                view=view,
                attachments=[],
            )

        return cb

    async def _back_to_seasons(self, inter: discord.Interaction) -> None:
        if self.season_context is None:
            await self._back_to_shows(inter)
            return

        if not await _defer_component_interaction_safely(inter, "back to seasons"):
            return

        seasons, root_episodes = self.season_context
        embed = season_browser_embed(
            self.show_name,
            seasons,
            root_episodes,
            queue_mode=self.queue_mode,
            page=self.season_page,
        )
        view = SeasonBrowserView(
            self.show_name,
            seasons,
            root_episodes,
            queue_mode=self.queue_mode,
            return_page=self.return_page,
            page=self.season_page,
        )

        await _edit_component_message_safely(
            inter,
            action_name="back to seasons",
            embed=embed,
            view=view,
            attachments=[],
        )

    async def _back_to_shows(self, inter: discord.Interaction) -> None:
        if not await _defer_component_interaction_safely(inter, "back to shows"):
            return
        shows = core.get_browse_shows()
        await _edit_component_message_safely(
            inter,
            action_name="back to shows",
            embed=show_browser_embed(shows, self.return_page, queue_mode=self.queue_mode),
            view=ShowBrowserView(shows, self.return_page, queue_mode=self.queue_mode),
            attachments=[],
        )


def _stream_categories():
    categories = core.get_stream_categories()
    categories.insert(5, "Stremio")
    return categories


def _stremio_shows(scope=None):
    return stremio_accounts.grouped(core.stremio_rows(), scope)


def stremio_account_embed():
    return discord.Embed(title="Stremio", description="Choose Goonflix or Personal for series, or Movies for films shared by everyone.", color=COLOR_BROWSE)


class StremioAccountView(View):
    def __init__(self, return_page=0):
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.return_page = return_page
        for scope, label in (("goonflix", "Goonflix"), ("personal", "Personal"), ("movies", "Movies")):
            button = Button(label=label, style=discord.ButtonStyle.primary, row=0)
            button.callback = self._open(scope)
            self.add_item(button)
        button = Button(label="↩ Categories", style=discord.ButtonStyle.secondary, row=1)
        button.callback = self._back
        self.add_item(button)

    def _open(self, scope):
        async def open_account(inter):
            if await _defer_component_interaction_safely(inter, "Stremio account"):
                view = StremioAccountListView(scope, 0, self.return_page)
                await _edit_component_message_safely(inter, action_name="Stremio account",
                    embed=view.embed, view=view, attachments=[])
        return open_account

    async def _back(self, inter):
        if await _defer_component_interaction_safely(inter, "back to stream categories"):
            await _edit_component_message_safely(inter, action_name="back to stream categories",
                embed=stream_category_browser_embed(self.return_page),
                view=StreamCategoryBrowserView(self.return_page), attachments=[])


class StremioAccountListView(View):
    def __init__(self, scope, page, return_page=0):
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.scope, self.return_page = scope, return_page
        movies = scope == "movies"
        if movies:
            rows = {key: {"label": movie_label(row)} for key, row in core.movie_rows().items()}
        else:
            rows = _stremio_shows(scope)
        size = core.SHOWS_PER_PAGE
        pages = max(1, (len(rows)+size-1)//size)
        self.page = page = max(0,min(page,pages-1))
        self.add_item(MovieSelect(rows, page) if movies else StremioSelect(rows, page, scope=scope))
        start = page*size
        lines = [f"{i:>2}. **{row['label'][:140]}**"
                 for i,row in enumerate(list(rows.values())[start:start+size],start+1)]
        self.embed = discord.Embed(title=f"Stremio · {scope.title()} · Page {page+1} of {pages}",
            description="\n".join(lines) or ("No saved movies yet." if movies else "No saved playlists for this account group."), color=COLOR_BROWSE)
        for label, target in (("⬅", page-1),("➡", page+1),("↩ Stremio", None)):
            if target is not None and not 0<=target<pages:
                continue
            button=Button(label=label,style=discord.ButtonStyle.secondary,row=1)
            button.callback=self._navigation(target)
            self.add_item(button)

    def _navigation(self, target):
        async def navigate(inter):
            if not await _defer_component_interaction_safely(inter, "Stremio list navigation"):
                return
            if target is None:
                view,embed=StremioAccountView(self.return_page),stremio_account_embed()
            else:
                view=StremioAccountListView(self.scope,target,self.return_page)
                embed=view.embed
            await _edit_component_message_safely(inter,action_name="Stremio list navigation",
                embed=embed,view=view,attachments=[])
        return navigate


class StremioSeasonView(View):
    def __init__(self, show, parent, page=0):
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        seasons = dict(sorted(show["seasons"].items(), key=lambda pair: pair[1]["number"]))
        self.add_item(StremioSelect(seasons, page, seasons=True))
        labels = [option.label for option in self.children[0].options]
        self.embed = discord.Embed(title=show["label"][:250], description="\n".join(labels), color=COLOR_BROWSE)

        def navigation(label, target):
            button = Button(label=label, style=discord.ButtonStyle.secondary, row=1)
            async def navigate(inter):
                if not await _defer_component_interaction_safely(inter, "Stremio navigation"):
                    return
                if target is None:
                    view = StremioAccountListView(parent.scope, parent.page, parent.return_page)
                    embed = view.embed
                else:
                    view = StremioSeasonView(show, parent, target)
                    embed = view.embed
                await _edit_component_message_safely(
                    inter, action_name="Stremio navigation", embed=embed, view=view, attachments=[])
            button.callback = navigate
            self.add_item(button)

        if page:
            navigation("⬅", page - 1)
        if (page + 1) * core.SHOWS_PER_PAGE < len(seasons):
            navigation("➡", page + 1)
        navigation("🔙 Stremio", None)




def _stream_count(category):
    if category == "Stremio":
        shows, movies = len(_stremio_shows()), len(core.movie_rows())
        return f"{shows} show{'s' if shows != 1 else ''} · {movies} movie{'s' if movies != 1 else ''}"
    count = len(core.get_streams(category))
    noun = "stream"
    return f"{count} {noun}{'s' if count != 1 else ''}"


class StremioSelect(Select):
    def __init__(self, rows, page, *, seasons=False, scope=None):
        self.seasons = seasons
        self.scope = scope
        start = page * core.SHOWS_PER_PAGE
        self.entries = list(rows.items())[start:start + core.SHOWS_PER_PAGE]
        def short_label(row):
            label = row.get("label",row["title"])
            if not seasons and self.scope == "personal":
                owner = row["account"]
                return f"{row['title'][:97-len(owner)]} · {owner}"
            return label[:100]
        options = [discord.SelectOption(label=short_label(row), value=str(i))
                   for i, (_, row) in enumerate(self.entries)]
        super().__init__(placeholder="Choose a season" if seasons else "Choose a show", disabled=not options, row=0,
                         options=options or [discord.SelectOption(label="No playlists yet")])

    async def callback(self, inter):
        if not await _defer_component_interaction_safely(inter, "Stremio playlist"):
            return
        if not self.entries:
            return
        key, saved = self.entries[int(self.values[0])]
        if not self.seasons:
            show = _stremio_shows(self.scope).get(key)
            if not show:
                await inter.followup.send("Reopen Stremio to refresh.", ephemeral=True)
                return
            old_pairs = {(k,r["gf3_token"]) for k,r in saved["seasons"].items()}
            current_pairs = {(k,r["gf3_token"]) for k,r in show["seasons"].items()}
            if old_pairs != current_pairs:
                await inter.followup.send("This playlist list changed. Reopen Stremio to refresh.", ephemeral=True)
                return
            if stremio_accounts.needs_variant(show):
                view = StremioSeasonView(show, self.view)
                await _edit_component_message_safely(
                    inter, action_name="Stremio seasons", embed=view.embed, view=view, attachments=[])
                return
            key, saved = next(iter(saved["seasons"].items()))
        row = core.stremio_rows().get(key)
        if not core.GF3_ENABLED:
            message = "Goonflix show playback is disabled."
        elif not row or row["gf3_token"] != saved["gf3_token"]:
            message = "This playlist changed. Reopen Stremio to refresh."
        elif (core.tv.gf3_session and core.tv.gf3_session.token == row["gf3_token"]
              or any(item.get("gf3_token") == row["gf3_token"] for item in core.play_queue)):
            message = "This playlist is already playing or queued."
        else:
            started = await submit_gf3_show(row["gf3_token"], row["title"], saved=True)
            if update_panel is not None:
                await update_panel()
            message = (core.tv.gf3_notice if started else "") or f"Submitted {row['title']} for playback."
        await inter.followup.send(message, ephemeral=True)




def stream_category_browser_embed(page: int) -> discord.Embed:
    categories = _stream_categories()
    total_pg = max(1, (len(categories) + core.SHOWS_PER_PAGE - 1) // core.SHOWS_PER_PAGE)
    start = page * core.SHOWS_PER_PAGE
    end = min(start + core.SHOWS_PER_PAGE, len(categories))

    lines = []
    for i, category in enumerate(categories[start:end], start=1):
        lines.append(f"`{i:>2}.` **{category}**  ·  {_stream_count(category)}")

    if not lines:
        lines.append("No saved stream categories found.\n\nUse **➕ Add Streams** on the TV panel to submit a stream.")

    e = discord.Embed(
        title=f"📡  Stream Categories  ·  Page {page + 1} of {total_pg}",
        description="\n".join(lines),
        color=COLOR_BROWSE,
    )
    e.set_footer(text="Select a category below to browse streams")
    return e


def stream_browser_embed(category: str, page: int) -> discord.Embed:
    if category == "Stremio":
        return stremio_account_embed()
    streams = core.get_streams(category)
    total_pg = max(1, (len(streams) + core.SHOWS_PER_PAGE - 1) // core.SHOWS_PER_PAGE)
    start = page * core.SHOWS_PER_PAGE
    end = min(start + core.SHOWS_PER_PAGE, len(streams))

    lines = []
    current_name = core.tv.current_stream_name if core.tv.current_media_kind == core.MEDIA_KIND_STREAM else None
    for i, stream in enumerate(streams[start:end], start=1):
        marker = "▶ " if current_name == stream.get("name") and core.tv.current_stream_category == category else ""
        source_type = str(stream.get("source_type", "")).lower()
        source_badge = "  🎵" if source_type == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify") else ("  🎬" if source_type == getattr(core, "STREAM_SOURCE_YOUTUBE", "youtube") else "")
        lines.append(f"`{i:>2}.` {marker}**{stream.get('name', 'Unknown')}**{source_badge}")

    if not lines:
        lines.append("No streams found in this category.\n\nUse **➕ Add Streams** on the TV panel to submit a stream.")

    e = discord.Embed(
        title=f"📡  {category}  ·  Page {page + 1} of {total_pg}",
        description="\n".join(lines),
        color=COLOR_BROWSE,
    )
    e.set_footer(text="Select a stream below to start playback")
    return e


class StreamCategorySelect(Select):
    def __init__(self, page: int) -> None:
        self.page = page
        categories = _stream_categories()
        start = page * core.SHOWS_PER_PAGE
        end = min(start + core.SHOWS_PER_PAGE, len(categories))
        page_categories = categories[start:end]

        options = []
        for category in page_categories[:25]:
            options.append(
                discord.SelectOption(
                    label=category[:100],
                    value=category,
                    description=f"{_stream_count(category)}"[:100],
                    emoji="📡",
                )
            )

        super().__init__(
            placeholder="Choose a stream category...",
            min_values=1,
            max_values=1,
            options=options or [
                discord.SelectOption(
                    label="No Categories Yet",
                    value="__none__",
                    description="Use Add Streams on the TV panel",
                    emoji="➕",
                )
            ],
            row=0,
        )
        self.disabled = len(options) == 0

    async def callback(self, inter: discord.Interaction) -> None:
        category = self.values[0]
        if category == "__none__":
            await inter.response.send_modal(StreamSubmitModal(close_source_on_submit=True, source_message=inter.message))
            return

        if not await _defer_component_interaction_safely(inter, "stream category select"):
            return
        await _edit_component_message_safely(
            inter,
            action_name="stream category select",
            embed=stream_browser_embed(category, 0),
            view=StremioAccountView(self.page) if category == "Stremio" else
                 StreamBrowserView(category, 0, return_page=self.page),
            attachments=[],
        )


class StreamCategoryBrowserView(View):
    def __init__(self, page: int) -> None:
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.page = page
        categories = _stream_categories()

        self.add_item(StreamCategorySelect(page))

        start = page * core.SHOWS_PER_PAGE
        end = min(start + core.SHOWS_PER_PAGE, len(categories))

        if page > 0:
            prev_btn = Button(label="⬅", style=discord.ButtonStyle.secondary, row=1)
            prev_btn.callback = self._make_page_cb(page - 1)
            self.add_item(prev_btn)

        if end < len(categories):
            next_btn = Button(label="➡", style=discord.ButtonStyle.secondary, row=1)
            next_btn.callback = self._make_page_cb(page + 1)
            self.add_item(next_btn)

    def _make_page_cb(self, new_page: int):
        async def cb(inter: discord.Interaction) -> None:
            if not await _defer_component_interaction_safely(inter, "stream category page"):
                return
            await _edit_component_message_safely(
                inter,
                action_name="stream category page",
                embed=stream_category_browser_embed(new_page),
                view=StreamCategoryBrowserView(new_page),
                attachments=[],
            )
        return cb


class StreamSelect(Select):
    def __init__(self, category: str, page: int) -> None:
        self.category = category
        self.page = page
        streams = core.get_streams(category)
        start = page * core.SHOWS_PER_PAGE
        end = min(start + core.SHOWS_PER_PAGE, len(streams))
        page_streams = streams[start:end]

        options = []
        for stream in page_streams[:25]:
            name = stream.get("name", "Unknown")
            source_type = str(stream.get("source_type", "")).lower()
            desc = "Play this live stream"
            if source_type == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify"):
                desc = f"Open Spotify in {getattr(core, 'SPOTIFY_BROWSER_LABEL', 'browser')} and show metadata"
            elif source_type == getattr(core, "STREAM_SOURCE_YOUTUBE", "youtube"):
                desc = "Resolve via yt-dlp then play in VLC"
            options.append(
                discord.SelectOption(
                    label=name[:100],
                    value=name,
                    description=desc[:100],
                    emoji="🎵" if source_type == getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify") else ("🎬" if source_type == getattr(core, "STREAM_SOURCE_YOUTUBE", "youtube") else "📡"),
                )
            )

        super().__init__(
            placeholder="Choose a stream to play...",
            min_values=1,
            max_values=1,
            options=options or [
                discord.SelectOption(
                    label="No Streams",
                    value="__none__",
                    description="Use Add Streams on the TV panel",
                    emoji="➕",
                )
            ],
            row=0,
        )
        self.disabled = len(options) == 0

    async def callback(self, inter: discord.Interaction) -> None:
        stream_name = self.values[0]
        if stream_name == "__none__":
            await inter.response.send_modal(StreamSubmitModal(close_source_on_submit=True, source_message=inter.message))
            return

        stream = core.get_stream_by_name(self.category, stream_name)
        if not stream:
            await inter.response.send_message("That stream could not be found.", ephemeral=True)
            return

        await inter.response.defer()

        source_type = str(stream.get("source_type", "")).lower()
        stream_url_value = str(stream.get("url") or "").strip()
        if source_type not in {
            getattr(core, "STREAM_SOURCE_DIRECT", "direct"),
            getattr(core, "STREAM_SOURCE_YOUTUBE", "youtube"),
            getattr(core, "STREAM_SOURCE_SPOTIFY", "spotify"),
        }:
            if spotify_tools.is_spotify_url(stream_url_value):
                source_type = core.STREAM_SOURCE_SPOTIFY
            elif yt_tools.is_youtube_url(stream_url_value):
                source_type = core.STREAM_SOURCE_YOUTUBE
            else:
                source_type = core.STREAM_SOURCE_DIRECT

        play_now, reserved = await _reserve_stream_start(False)

        youtube_is_playlist = False
        if source_type == core.STREAM_SOURCE_YOUTUBE:
            checker = getattr(core, "is_youtube_playlist_url", None)
            if callable(checker):
                try:
                    youtube_is_playlist = bool(checker(stream_url_value))
                except Exception:
                    youtube_is_playlist = False

        playlist_items = await _get_youtube_playlist_items_if_needed(stream_url_value, source_type)
        playlist_total = _playlist_total_from_items(playlist_items)

        if youtube_is_playlist and not playlist_items:
            if reserved:
                await _release_stream_start_reservation()
            await _edit_original_stream_notice(
                inter,
                discord.Embed(
                    title="⚠️  Could Not Load YouTube Playlist",
                    description=(
                        "That saved stream is a YouTube playlist, but no videos came back from the lightweight playlist lookup. "
                        "I did not try to resolve the playlist URL as a single video."
                    ),
                    color=COLOR_ERROR,
                ),
            )
            return
        spotify_is_collection = False
        if source_type == core.STREAM_SOURCE_SPOTIFY:
            checker = getattr(core, "is_spotify_collection_url", None)
            if callable(checker):
                try:
                    spotify_is_collection = bool(checker(stream_url_value))
                except Exception:
                    spotify_is_collection = False

        spotify_collection_items = await _get_spotify_collection_items_if_needed(stream_url_value, source_type)
        spotify_collection_total = _spotify_collection_total_from_items(spotify_collection_items)
        spotify_collection_type = _spotify_collection_type_from_items(spotify_collection_items)
        spotify_collection_name = _spotify_collection_name_from_items(
            spotify_collection_items,
            "Spotify Album" if spotify_collection_type == "album" else "Spotify Playlist",
        )

        if spotify_is_collection and not spotify_collection_items:
            if reserved:
                await _release_stream_start_reservation()
            await _edit_original_stream_notice(
                inter,
                discord.Embed(
                    title="⚠️  Could Not Load Spotify Playlist",
                    description=(
                        "No tracks came back from Spotify. The playlist/album may be private, deleted, empty, "
                        "or blocked from the current Spotify scraper login."
                    ),
                    color=COLOR_ERROR,
                ),
            )
            return

        play_url = stream_url_value
        play_name = stream_name
        play_category = self.category
        play_youtube_metadata: dict[str, str] = {}
        queued_playlist_count = 0
        queued_spotify_collection_count = 0

        if playlist_items:
            first_playlist_item = playlist_items[0]
            play_url = str(first_playlist_item.get("url") or stream_url_value).strip() or stream_url_value
            play_name = _playlist_entry_name(first_playlist_item, stream_name)
            play_category = _playlist_entry_category(first_playlist_item, self.category)
            play_youtube_metadata = _playlist_entry_playback_metadata(first_playlist_item)
        elif spotify_collection_items:
            first_spotify_item = spotify_collection_items[0]
            play_url = str(first_spotify_item.get("url") or first_spotify_item.get("open_url") or stream_url_value).strip() or stream_url_value
            play_name = _spotify_entry_name(first_spotify_item, stream_name)
            play_category = _spotify_entry_category(first_spotify_item, self.category)

        try:
            if not play_now:
                if playlist_items:
                    queued = _queue_youtube_playlist_items(
                        playlist_items,
                        added_by=inter.user.display_name,
                        stream_category=self.category,
                        start_index=0,
                        playlist_url=stream_url_value,
                    )
                    queued_playlist_count = len(queued)
                elif spotify_collection_items:
                    queued = _queue_spotify_collection_items(
                        spotify_collection_items,
                        added_by=inter.user.display_name,
                        stream_category=self.category,
                        start_index=0,
                        collection_url=stream_url_value,
                    )
                    queued_spotify_collection_count = len(queued)
                else:
                    _queue_stream_for_later(
                        stream_name,
                        stream_url_value,
                        inter.user.display_name,
                        self.category,
                        source_type,
                    )

                if update_panel is not None:
                    await update_panel()

                source_label = _stream_source_label(source_type)

                if playlist_items:
                    notice_title = "📑  YouTube Playlist Queued"
                    notice_name = play_name
                    notice_category = play_category
                    notice_text = (
                        f"Playlist found: **{_playlist_total_label(playlist_total)}**. "
                        f"Queued **{queued_playlist_count}** video(s) for the rolling buffer. yt-dlp resolves each video only when it is about to play."
                    )
                elif spotify_collection_items:
                    notice_title = _spotify_collection_title(spotify_collection_type, queued=True)
                    notice_name = spotify_collection_name
                    notice_category = play_category
                    notice_text = (
                        f"{('Album' if spotify_collection_type == 'album' else 'Playlist')} found: "
                        f"**{_spotify_collection_total_label(spotify_collection_total, spotify_collection_type)}**. "
                        f"Queued **{queued_spotify_collection_count}** track(s) for the rolling buffer. More will be added as it plays."
                    )
                else:
                    notice_title = "📑  Stream Queued"
                    notice_name = stream_name
                    notice_category = self.category
                    notice_text = "It will play automatically after the current stream ends."

                await _edit_original_stream_notice(
                    inter,
                    discord.Embed(
                        title=notice_title,
                        description=(
                            f"**{notice_name}**\n"
                            f"Category: **{notice_category}**\n"
                            f"Type: **{source_label}**\n\n"
                            f"{notice_text}"
                        ),
                        color=COLOR_QUEUE,
                    ),
                )
                return

            if playlist_items:
                queued_playlist_count = len(
                    _queue_youtube_playlist_items(
                        playlist_items,
                        added_by=inter.user.display_name,
                        stream_category=self.category,
                        start_index=1,
                        playlist_url=stream_url_value,
                        auto_prefetch=False,
                    )
                )
            elif spotify_collection_items:
                queued_spotify_collection_count = len(
                    _queue_spotify_collection_items(
                        spotify_collection_items,
                        added_by=inter.user.display_name,
                        stream_category=self.category,
                        start_index=1,
                        collection_url=stream_url_value,
                    )
                )

            if core.rumble_media.handles(play_url):
                start_reserved, reserved = reserved, False
                try:
                    played_name, _ = await _start_submitted_stream(
                        play_category, play_name, play_url, source_type,
                        inter.user.display_name, reserved=start_reserved,
                    )
                except core.rumble_media.RumbleError as exc:
                    await _edit_original_stream_notice(inter, discord.Embed(
                        title="Rumble playback unavailable", description=str(exc), color=COLOR_ERROR,
                    ))
                    return
                await _edit_original_stream_notice(inter, discord.Embed(
                    title="Playing Rumble", description=played_name, color=COLOR_QUEUE,
                ))
                return

            await core.tv.start_stream(play_category, play_name, play_url, source_type,
                                       youtube_metadata=play_youtube_metadata)
            if reserved:
                await _release_stream_start_reservation()
                reserved = False

            # Do not schedule hidden YouTube prefetch after playback starts.

            played_name = core.tv.current_stream_title or core.tv.current_stream_name or play_name
            played_category = core.tv.current_stream_category or play_category
            played_source_type = core.tv.current_stream_source_type or source_type
            played_url = core.tv.current_stream_original_url or play_url

            core.log_history(
                f"Stream · {played_category}",
                played_name,
                0,
                "stream:selected",
                user=inter.user.display_name,
                stream_url=played_url,
                stream_original_url=played_url,
                stream_source_type=played_source_type,
                stream_category=played_category,
                stream_title=core.tv.current_stream_title or played_name,
                stream_uploader=core.tv.current_stream_uploader or played_category,
            )

            if update_panel is not None:
                await update_panel()

            source_label = _stream_source_label(played_source_type)

            if playlist_items:
                playlist_note = (
                    f"\nPlaylist found: **{_playlist_total_label(playlist_total)}**. "
                    f"Added **{queued_playlist_count}** upcoming video(s) to the rolling queue."
                )
            elif spotify_collection_items:
                playlist_note = (
                    f"\n{('Album' if spotify_collection_type == 'album' else 'Playlist')} found: "
                    f"**{_spotify_collection_total_label(spotify_collection_total, spotify_collection_type)}**. "
                    f"Added **{queued_spotify_collection_count}** upcoming track(s) to the rolling queue."
                )
            else:
                playlist_note = ""

            await _edit_original_stream_notice(
                inter,
                discord.Embed(
                    title="📡  Loading Stream",
                    description=(
                        f"**{played_name}**\n"
                        f"Category: **{played_category}**\n"
                        f"Type: **{source_label}**{playlist_note}"
                    ),
                    color=COLOR_QUEUE,
                ),
            )
        except Exception:
            if reserved:
                await _release_stream_start_reservation()
            raise


class StreamBrowserView(View):
    def __init__(self, category: str, page: int, return_page: int = 0) -> None:
        super().__init__(timeout=BROWSER_VIEW_TIMEOUT_SECONDS)
        self.category = category
        self.page = page
        self.return_page = return_page

        streams = core.get_streams(category)
        self.add_item(StreamSelect(category, page))

        start = page * core.SHOWS_PER_PAGE
        end = min(start + core.SHOWS_PER_PAGE, len(streams))

        if page > 0:
            prev_btn = Button(label="⬅", style=discord.ButtonStyle.secondary, row=1)
            prev_btn.callback = self._make_page_cb(page - 1)
            self.add_item(prev_btn)

        if end < len(streams):
            next_btn = Button(label="➡", style=discord.ButtonStyle.secondary, row=1)
            next_btn.callback = self._make_page_cb(page + 1)
            self.add_item(next_btn)

        back_btn = Button(label="🔙 Categories", style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._back_to_categories
        self.add_item(back_btn)

    def _make_page_cb(self, new_page: int):
        category = self.category
        return_page = self.return_page

        async def cb(inter: discord.Interaction) -> None:
            if not await _defer_component_interaction_safely(inter, "stream browser page"):
                return
            await _edit_component_message_safely(
                inter,
                action_name="stream browser page",
                embed=stream_browser_embed(category, new_page),
                view=StreamBrowserView(category, new_page, return_page=return_page),
                attachments=[],
            )
        return cb

    async def _back_to_categories(self, inter: discord.Interaction) -> None:
        if not await _defer_component_interaction_safely(inter, "back to stream categories"):
            return
        await _edit_component_message_safely(
            inter,
            action_name="back to stream categories",
            embed=stream_category_browser_embed(self.return_page),
            view=StreamCategoryBrowserView(self.return_page),
            attachments=[],
        )
