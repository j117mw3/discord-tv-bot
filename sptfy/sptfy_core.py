from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

try:
    from . import sp
    from . import lyrics
except ImportError:
    import sp  # type: ignore
    import lyrics  # type: ignore

log = logging.getLogger("tv_bot")


def is_spotify_url(value: str) -> bool:
    return sp.is_spotify_url(value)


def is_spotify_track_url(value: str) -> bool:
    checker = getattr(sp, "is_spotify_track_url", None)
    if callable(checker):
        return checker(value)
    return False


def is_spotify_playlist_url(value: str) -> bool:
    checker = getattr(sp, "is_spotify_playlist_url", None)
    if callable(checker):
        return checker(value)
    return False


def is_spotify_album_url(value: str) -> bool:
    checker = getattr(sp, "is_spotify_album_url", None)
    if callable(checker):
        return checker(value)
    return False


def is_spotify_collection_url(value: str) -> bool:
    return is_spotify_playlist_url(value) or is_spotify_album_url(value)


def extract_track_id(value: str) -> str:
    return sp.extract_track_id(value)


def fetch_track_metadata(track_id: str) -> Dict[str, Any]:
    return sp.fetch_track_metadata(track_id)


def prepare_spotify_track_metadata(url: str) -> Dict[str, Any]:
    return sp.prepare_spotify_track_metadata(url)


def fetch_playlist_tracks(playlist_url: str, limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, Any]]:
    getter = getattr(sp, "fetch_playlist_tracks", None)
    if callable(getter):
        return getter(playlist_url, limit=limit, offset=offset)
    return []


def fetch_album_tracks(album_url: str, limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, Any]]:
    getter = getattr(sp, "fetch_album_tracks", None)
    if callable(getter):
        return getter(album_url, limit=limit, offset=offset)
    return []


def get_playlist_metadata(playlist_url: str) -> Dict[str, Any]:
    getter = getattr(sp, "get_playlist_metadata", None)
    if callable(getter):
        return getter(playlist_url)
    return {"name": "Spotify Playlist", "total_tracks": 0, "owner": "", "type": "playlist"}


def get_album_metadata(album_url: str) -> Dict[str, Any]:
    getter = getattr(sp, "get_album_metadata", None)
    if callable(getter):
        return getter(album_url)
    return {"name": "Spotify Album", "total_tracks": 0, "owner": "", "type": "album"}


def fetch_collection_tracks(collection_url: str, limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, Any]]:
    getter = getattr(sp, "fetch_collection_tracks", None)
    if callable(getter):
        return getter(collection_url, limit=limit, offset=offset)
    if is_spotify_album_url(collection_url):
        return fetch_album_tracks(collection_url, limit=limit, offset=offset)
    if is_spotify_playlist_url(collection_url):
        return fetch_playlist_tracks(collection_url, limit=limit, offset=offset)
    return []


def get_collection_metadata(collection_url: str) -> Dict[str, Any]:
    getter = getattr(sp, "get_collection_metadata", None)
    if callable(getter):
        return getter(collection_url)
    if is_spotify_album_url(collection_url):
        return get_album_metadata(collection_url)
    if is_spotify_playlist_url(collection_url):
        return get_playlist_metadata(collection_url)
    return {}


def prepare_spotify_track(url: str) -> Dict[str, Any]:
    return sp.prepare_spotify_track(url)


def open_spotify_in_edge_minimized(url: str, auto_close_after_ms: int = 0) -> Dict[str, Any]:
    return sp.open_spotify_in_edge_minimized(url, auto_close_after_ms=auto_close_after_ms)


def close_spotify_browser(browser_info: Optional[Dict[str, Any]]) -> None:
    sp.close_spotify_browser(browser_info)


def normalize_lyrics_lines(raw_lyrics: Any) -> List[Dict[str, Any]]:
    try:
        return lyrics.normalize_lyrics_lines(raw_lyrics)
    except Exception:
        if not isinstance(raw_lyrics, list):
            return []

        result: List[Dict[str, Any]] = []
        for line in raw_lyrics:
            if not isinstance(line, dict):
                continue
            try:
                timestamp = float(line.get("timestamp", 0.0))
            except Exception:
                continue
            text = str(line.get("text") or "").strip()
            if text:
                result.append({"timestamp": timestamp, "text": text})

        result.sort(key=lambda item: float(item.get("timestamp", 0.0)))
        return result


def set_lyrics_buffer(seconds: float) -> None:
    lyrics.set_lyrics_buffer(seconds)


def close_current_karaoke(invalidate_pending: bool = True) -> None:
    lyrics.close_current_karaoke(invalidate_pending=invalidate_pending)


def fetch_synced_lyrics(artist: str, title: str) -> List[Dict[str, Any]]:
    return lyrics.fetch_synced_lyrics(artist, title)


def fetch_album_art_from_track_url(track_url: str) -> Optional[str]:
    return lyrics.fetch_album_art_from_track_url(track_url)


def start_lyrics_display(
    artist: str,
    title: str,
    duration_ms: int,
    track_url: Optional[str] = None,
    prefetched_lyrics: Optional[List[Dict[str, Any]]] = None,
    prefetched_album_art_url: Optional[str] = None,
    lyrics_prefetched: bool = False,
    playback_reference_started_at: Optional[float] = None,
) -> None:
    lyrics.start_lyrics_display(
        artist,
        title,
        duration_ms,
        track_url=track_url,
        prefetched_lyrics=prefetched_lyrics,
        prefetched_album_art_url=prefetched_album_art_url,
        lyrics_prefetched=lyrics_prefetched,
        playback_reference_started_at=playback_reference_started_at,
    )


def consume_prefetched_spotify_data(
    item: Dict[str, Any],
    *,
    stream_source_spotify: str = "spotify",
) -> Optional[Dict[str, Any]]:
    source_type = str(item.get("stream_source_type") or "").strip().lower()
    if source_type != stream_source_spotify:
        return None

    spotify_status = str(
        item.get("spotify_prefetch_status")
        or item.get("prefetch_status")
        or ""
    ).strip().lower()

    metadata = item.get("resolved_spotify_metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    prefetched_lyrics = normalize_lyrics_lines(item.get("prefetched_lyrics"))
    album_art_url = str(item.get("prefetched_album_art_url") or "").strip()

    if not metadata and not prefetched_lyrics and not album_art_url and spotify_status not in {"ready", "no_lyrics"}:
        return None

    return {
        "metadata": dict(metadata),
        "lyrics": prefetched_lyrics,
        "album_art_url": album_art_url,
        "lyrics_prefetched": spotify_status in {"ready", "no_lyrics"},
        "status": spotify_status,
    }


def prepare_spotify_prefetch_data(
    original_url: str,
    fallback_name: str = "",
    *,
    karaoke_enabled: bool = True,
) -> Dict[str, Any]:
    spotify_data: Dict[str, Any] = {}
    try:
        raw_spotify_data = prepare_spotify_track(original_url)
        if isinstance(raw_spotify_data, dict):
            spotify_data = dict(raw_spotify_data)
    except Exception as e:
        log.warning("[Spotify Prefetch] Metadata failed for %s: %s", original_url, e)
        spotify_data = {}

    display_title = str(
        spotify_data.get("display_title")
        or fallback_name
        or "Spotify Track"
    ).strip() or "Spotify Track"

    artists = str(spotify_data.get("artists") or "Spotify").strip() or "Spotify"

    try:
        duration_ms = int(spotify_data.get("duration_ms") or 0)
    except Exception:
        duration_ms = 0

    safe_metadata: Dict[str, Any] = {
        "display_title": display_title,
        "artists": artists,
        "duration_ms": duration_ms,
        "open_url": str(spotify_data.get("open_url") or original_url).strip() or original_url,
    }

    prefetched_lyrics: List[Dict[str, Any]] = []
    if karaoke_enabled:
        try:
            prefetched_lyrics = normalize_lyrics_lines(fetch_synced_lyrics(artists, display_title))
        except Exception as e:
            log.warning("[Spotify Prefetch] Lyrics failed for %s — %s: %s", artists, display_title, e)
            prefetched_lyrics = []

    album_art_url = ""
    try:
        album_art_url = str(fetch_album_art_from_track_url(original_url) or "").strip()
    except Exception as e:
        log.warning("[Spotify Prefetch] Album art failed for %s: %s", original_url, e)
        album_art_url = ""

    return {
        "metadata": safe_metadata,
        "lyrics": prefetched_lyrics,
        "album_art_url": album_art_url,
    }


def apply_prefetched_spotify_result_to_item(
    item: Dict[str, Any],
    resolved: Dict[str, Any],
) -> bool:
    metadata = resolved.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    prefetched_lyrics = normalize_lyrics_lines(resolved.get("lyrics"))
    album_art_url = str(resolved.get("album_art_url") or "").strip()

    item["resolved_spotify_metadata"] = dict(metadata)
    item["prefetched_lyrics"] = prefetched_lyrics

    if album_art_url:
        item["prefetched_album_art_url"] = album_art_url
    else:
        item.pop("prefetched_album_art_url", None)

    item["spotify_prefetch_status"] = "ready" if prefetched_lyrics else "no_lyrics"
    item["prefetch_status"] = item["spotify_prefetch_status"]
    item.pop("spotify_prefetch_error", None)
    item.pop("prefetch_error", None)

    title = str(metadata.get("display_title") or "").strip()
    artists = str(metadata.get("artists") or "").strip()

    if title:
        item["stream_name"] = title[:100]
    if artists:
        item["stream_category"] = artists[:100]

    return True


def apply_spotify_prefetch_error_to_item(item: Dict[str, Any], error_text: str) -> bool:
    item["spotify_prefetch_status"] = "error"
    item["prefetch_status"] = "error"
    item["spotify_prefetch_error"] = str(error_text or "Unknown Spotify prefetch error")[:500]
    return True


def prepare_spotify_playback(
    stream_url: str,
    *,
    fallback_name: str = "Spotify Track",
    spotify_prefetched: Optional[Dict[str, Any]] = None,
    karaoke_enabled: bool = True,
    playback_reference_started_at: Optional[float] = None,
) -> Dict[str, Any]:
    spotify_prefetched = spotify_prefetched if isinstance(spotify_prefetched, dict) else {}

    spotify_data = prepare_spotify_track(stream_url)
    if not isinstance(spotify_data, dict):
        raise RuntimeError("sptfy_core.py did not return Spotify track data")

    display_title = str(
        spotify_data.get("display_title")
        or fallback_name
        or "Spotify Track"
    ).strip() or "Spotify Track"

    artists = str(spotify_data.get("artists") or "Spotify").strip() or "Spotify"

    try:
        duration_ms = int(spotify_data.get("duration_ms", 0) or 0)
    except Exception:
        duration_ms = 0

    spotify_open_url = str(spotify_data.get("open_url") or "").strip()
    if not spotify_open_url:
        raise RuntimeError("sptfy_core.py did not return a Spotify open_url")

    started_at = playback_reference_started_at if playback_reference_started_at is not None else time.monotonic()

    if karaoke_enabled:
        start_lyrics_display(
            artists,
            display_title,
            duration_ms,
            track_url=stream_url,
            prefetched_lyrics=spotify_prefetched.get("lyrics"),
            prefetched_album_art_url=spotify_prefetched.get("album_art_url"),
            lyrics_prefetched=bool(spotify_prefetched.get("lyrics_prefetched")),
            playback_reference_started_at=started_at,
        )

    browser_info = open_spotify_in_edge_minimized(
        spotify_open_url,
        auto_close_after_ms=0,
    )

    return {
        "metadata": spotify_data,
        "display_title": display_title,
        "artists": artists,
        "duration_ms": duration_ms,
        "open_url": spotify_open_url,
        "browser_info": browser_info,
        "playback_reference_started_at": started_at,
    }
