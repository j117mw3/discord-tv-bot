from __future__ import annotations

import logging
import time
import os
import platform
import subprocess
from typing import Any, Callable, Dict, List, Optional

try:
    from . import sp
    from . import lyrics
except ImportError:
    import sp  # type: ignore
    import lyrics  # type: ignore

log = logging.getLogger("tv_bot")

OS_NAME = platform.system().strip().lower()
IS_LINUX = OS_NAME == "linux"
AUDIO_DEVICE_NAME_HINTS = (
    "cable output",
    "vb-audio",
    "virtual cable",
    "voicemeeter",
    "stereo mix",
    "loopback",
    "blackhole",
    # Linux PipeWire/PulseAudio equivalents:
    "monitor",
    "pipewire",
    "pulse",
    "default",
)
AUDIO_DEVICE_ENV_VARS = ("SPOTIFY_AUDIO_DEVICE", "TV_AUDIO_DEVICE", "KARAOKE_AUDIO_DEVICE")


def _audio_device_override() -> str:
    for name in AUDIO_DEVICE_ENV_VARS:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _matches_device_override(device_name: str, override: str) -> bool:
    name = str(device_name or "").strip().lower()
    override_l = str(override or "").strip().lower()
    return bool(name and override_l and (override_l == name or override_l in name))


def _pactl_default_monitor_name() -> str:
    if not IS_LINUX:
        return ""
    try:
        proc = subprocess.run(
            ["pactl", "get-default-sink"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except Exception:
        return ""
    sink = (proc.stdout or "").strip()
    return f"{sink}.monitor" if sink else ""


def _find_virtual_audio_input_device(sd: Any) -> Optional[int]:
    """Best-effort lookup for a loopback/monitor input used by Spotify progress sync."""
    try:
        devices = sd.query_devices()
    except Exception:
        return None

    override = _audio_device_override()
    pactl_monitor = _pactl_default_monitor_name()
    best_fallback: Optional[int] = None
    best_hint: Optional[int] = None

    for idx, device in enumerate(devices):
        try:
            if int(device.get("max_input_channels") or 0) <= 0:
                continue
            name = str(device.get("name") or "").strip()
            lowered = name.lower()
        except Exception:
            continue

        if override and _matches_device_override(name, override):
            log.info("Spotify progress audio detection using override input: %s", name)
            return idx

        if pactl_monitor and (_matches_device_override(name, pactl_monitor) or lowered == pactl_monitor.lower()):
            log.info("Spotify progress audio detection using default monitor input: %s", name)
            return idx

        if best_fallback is None:
            best_fallback = idx

        if any(hint in lowered for hint in AUDIO_DEVICE_NAME_HINTS):
            if "monitor" in lowered:
                log.info("Spotify progress audio detection using monitor input: %s", name)
                return idx
            if best_hint is None:
                best_hint = idx

    if best_hint is not None:
        return best_hint

    try:
        default_input = sd.default.device[0]
        if default_input is not None and int(default_input) >= 0:
            return int(default_input)
    except Exception:
        pass

    return best_fallback


def wait_for_audio_detection(
    *,
    timeout_seconds: float = 20.0,
    threshold: float = 0.004,
    require_fresh_audio: bool = False,
    quiet_seconds: float = 0.35,
) -> Optional[float]:
    """Return monotonic time when Spotify audio is detected from a virtual/loopback input.

    This is intentionally best-effort. If sounddevice/numpy or the virtual input are not
    available, callers should fall back to starting the progress timer late instead of early.
    """
    try:
        import threading
        import numpy as np  # type: ignore
        import sounddevice as sd  # type: ignore
    except Exception as e:
        log.debug("[Spotify Progress] Audio detection unavailable: %s", e)
        return None

    try:
        timeout = max(1.0, float(timeout_seconds or 20.0))
    except Exception:
        timeout = 20.0

    try:
        audio_threshold = max(0.0001, float(threshold or 0.004))
    except Exception:
        audio_threshold = 0.004

    event = threading.Event()
    detected_at: Dict[str, float] = {"value": 0.0}
    quiet_since: Dict[str, Optional[float]] = {"value": None}
    quiet_ready: Dict[str, bool] = {"value": not bool(require_fresh_audio)}
    started_at = time.monotonic()

    def callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:
        if event.is_set():
            return
        try:
            rms = float(np.sqrt(np.mean(np.square(indata))))
        except Exception:
            return

        now = time.monotonic()

        if not quiet_ready["value"]:
            if rms < (audio_threshold * 0.5):
                if quiet_since["value"] is None:
                    quiet_since["value"] = now
                elif now - float(quiet_since["value"] or now) >= quiet_seconds:
                    quiet_ready["value"] = True
            else:
                quiet_since["value"] = None
            return

        if rms >= audio_threshold:
            detected_at["value"] = now
            event.set()

    device_index = _find_virtual_audio_input_device(sd)

    try:
        with sd.InputStream(
            device=device_index,
            channels=1,
            callback=callback,
            blocksize=1024,
        ):
            remaining = timeout - (time.monotonic() - started_at)
            while remaining > 0:
                if event.wait(timeout=min(0.25, remaining)):
                    break
                remaining = timeout - (time.monotonic() - started_at)
    except Exception as e:
        log.debug("[Spotify Progress] Audio detection failed: %s", e)
        return None

    value = float(detected_at.get("value") or 0.0)
    return value if value > 0 else None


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


def fetch_synced_lyrics(artist: str, title: str, duration_ms: Optional[int] = None) -> List[Dict[str, Any]]:
    return lyrics.fetch_synced_lyrics(artist, title, duration_ms)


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
    require_fresh_audio: bool = False,
    on_audio_start: Optional[Callable[[float], None]] = None,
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
        require_fresh_audio=bool(require_fresh_audio),
        on_audio_start=on_audio_start,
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




def _clean_spotify_title_for_lyrics(title: str, artists: str = "") -> str:
    """Return the best title string for lyric lookup only.

    Some Spotify metadata paths return display_title as "Song - Artist" or
    "Song – Artist". UI keeps display_title, but lyric lookup is more reliable
    with the raw song title.
    """
    cleaned = str(title or "").strip()
    artist_text = str(artists or "").strip()

    for sep in (" — ", " – ", " - ", "—", "–"):
        if sep in cleaned:
            left, right = cleaned.rsplit(sep, 1)
            right_norm = right.strip().lower()
            artist_norm = artist_text.lower()
            if artist_norm and (right_norm == artist_norm or right_norm in artist_norm or artist_norm in right_norm):
                cleaned = left.strip()
                break

    noisy_bits = (
        "(Official Audio)", "(Official Video)", "[Official Audio]", "[Official Video]",
        "(Audio)", "(Video)", "[Audio]", "[Video]",
    )
    for bit in noisy_bits:
        cleaned = cleaned.replace(bit, "")
    return cleaned.strip() or str(title or "Spotify Track").strip() or "Spotify Track"


def _spotify_lyrics_title_from_metadata(spotify_data: Dict[str, Any], display_title: str, artists: str) -> str:
    for key in ("title", "name", "track_name", "song", "trackTitle"):
        value = str(spotify_data.get(key) or "").strip()
        if value:
            return _clean_spotify_title_for_lyrics(value, artists)
    return _clean_spotify_title_for_lyrics(display_title, artists)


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
    lyrics_title = _spotify_lyrics_title_from_metadata(spotify_data, display_title, artists)

    try:
        duration_ms = int(spotify_data.get("duration_ms") or 0)
    except Exception:
        duration_ms = 0

    safe_metadata: Dict[str, Any] = {
        "display_title": display_title,
        "lyrics_title": lyrics_title,
        "artists": artists,
        "duration_ms": duration_ms,
        "open_url": str(spotify_data.get("open_url") or original_url).strip() or original_url,
        "metadata_ready": bool(spotify_data),
    }

    prefetched_lyrics: List[Dict[str, Any]] = []
    if karaoke_enabled:
        try:
            prefetched_lyrics = normalize_lyrics_lines(fetch_synced_lyrics(artists, lyrics_title, duration_ms))
        except Exception as e:
            log.warning("[Spotify Prefetch] Lyrics failed for %s — %s: %s", artists, lyrics_title, e)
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
    require_fresh_audio: bool = False,
    on_audio_start: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    spotify_prefetched = spotify_prefetched if isinstance(spotify_prefetched, dict) else {}

    prefetched_metadata = spotify_prefetched.get("metadata")
    if (
        isinstance(prefetched_metadata, dict)
        and bool(prefetched_metadata.get("metadata_ready"))
        and str(prefetched_metadata.get("open_url") or "").strip()
    ):
        spotify_data = dict(prefetched_metadata)
        log.info("Using prefetched Spotify metadata for playback: %s", stream_url)
    else:
        spotify_data = prepare_spotify_track(stream_url)

    if not isinstance(spotify_data, dict):
        raise RuntimeError("sptfy_core.py did not return Spotify track data")

    display_title = str(
        spotify_data.get("display_title")
        or fallback_name
        or "Spotify Track"
    ).strip() or "Spotify Track"

    artists = str(spotify_data.get("artists") or "Spotify").strip() or "Spotify"
    lyrics_title = _spotify_lyrics_title_from_metadata(spotify_data, display_title, artists)

    try:
        duration_ms = int(spotify_data.get("duration_ms", 0) or 0)
    except Exception:
        duration_ms = 0

    spotify_open_url = str(spotify_data.get("open_url") or "").strip()
    if not spotify_open_url:
        raise RuntimeError("sptfy_core.py did not return a Spotify open_url")

    # Use a fresh reference from right before lyrics/Edge startup. The caller may
    # have entered prepare_spotify_playback() before metadata/lyrics prep finished,
    # and using that earlier timestamp made fallback/catch-up math start too early.
    started_at = time.monotonic()

    if karaoke_enabled:
        start_lyrics_display(
            artists,
            lyrics_title,
            duration_ms,
            track_url=stream_url,
            prefetched_lyrics=spotify_prefetched.get("lyrics"),
            prefetched_album_art_url=spotify_prefetched.get("album_art_url"),
            lyrics_prefetched=bool(spotify_prefetched.get("lyrics_prefetched")),
            playback_reference_started_at=started_at,
            require_fresh_audio=bool(require_fresh_audio),
            on_audio_start=on_audio_start,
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
