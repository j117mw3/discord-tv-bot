from __future__ import annotations
from bot_env import setting

import json
import logging
import os
import platform
import signal
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import re
import html as html_lib
from pathlib import Path
from typing import Any, Dict, List, Optional

from spotify_scraper import SpotifyClient

log = logging.getLogger("tv_bot")

OS_NAME = platform.system().strip().lower()
IS_WINDOWS = OS_NAME == "windows"
IS_LINUX = OS_NAME == "linux"
SPOTIFY_BROWSER_LABEL = "Firefox" if IS_LINUX else "Edge"

SPOTIFY_OPEN_TRACK_URL = "https://open.spotify.com/track/{track_id}"
SPOTIFY_OPEN_PLAYLIST_URL = "https://open.spotify.com/playlist/{playlist_id}"
SPOTIFY_OPEN_ALBUM_URL = "https://open.spotify.com/album/{album_id}"

# Single tracks stay on the old SpotifyScraper/anonymous path.
# Playlists are read from Spotify's public embed page, so there is no credential file
# requirement and no authenticated playlist call.
# Albums use SpotifyScraper only as well.
_COLLECTION_INFO_CACHE: Dict[str, Dict[str, Any]] = {}
_COLLECTION_INFO_CACHE_TIME: Dict[str, float] = {}
COLLECTION_INFO_CACHE_SECONDS = 900.0
SPOTIFY_WEB_TIMEOUT_SECONDS = 20
SPOTIFY_WEB_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)


SPOTIFY_SHORT_LINK_HOSTS = {"spotify.link", "spotify.app.link"}


def _host_without_www(value: str) -> str:
    host = str(value or "").strip().lower()
    return host[4:] if host.startswith("www.") else host


def _resolve_spotify_short_link(value: str) -> str:
    """Resolve spotify.link/app.link URLs into their open.spotify.com target when possible."""
    raw = str(value or "").strip()
    if not raw:
        return raw

    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return raw

    host = _host_without_www(parsed.netloc)
    if host not in SPOTIFY_SHORT_LINK_HOSTS:
        return raw

    headers = {
        "User-Agent": SPOTIFY_WEB_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(raw, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=SPOTIFY_WEB_TIMEOUT_SECONDS) as response:
                resolved = str(response.geturl() or "").strip()
            if resolved and resolved != raw:
                return resolved
        except Exception as e:
            log.debug("Spotify short-link %s resolve with %s failed: %s", raw, method, e)

    return raw



def _spotify_url_type(value: str, *, resolve_short_link: bool = True) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""

    lowered = raw.lower()
    for item_type in ("track", "playlist", "album"):
        if lowered.startswith(f"spotify:{item_type}:"):
            return item_type

    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return ""

    host = _host_without_www(parsed.netloc)

    if host in SPOTIFY_SHORT_LINK_HOSTS and resolve_short_link:
        resolved = _resolve_spotify_short_link(raw)
        if resolved and resolved != raw:
            return _spotify_url_type(resolved, resolve_short_link=False)
        return "spotify"

    if not (host == "open.spotify.com" or host.endswith(".spotify.com")):
        return ""

    parts = [part for part in parsed.path.split("/") if part]
    if parts:
        first = parts[0].lower()
        if first in {"track", "playlist", "album"}:
            return first

    return ""


def is_spotify_url(value: str) -> bool:
    return bool(_spotify_url_type(value))


def is_spotify_track_url(value: str) -> bool:
    return _spotify_url_type(value) == "track"


def is_spotify_playlist_url(value: str) -> bool:
    return _spotify_url_type(value) == "playlist"


def is_spotify_album_url(value: str) -> bool:
    return _spotify_url_type(value) == "album"


def _extract_spotify_id(value: str, item_type: str) -> str:
    raw = (value or "").strip()
    if not raw:
        raise ValueError("Spotify URL is empty.")

    lowered = raw.lower()
    uri_prefix = f"spotify:{item_type}:"
    if lowered.startswith(uri_prefix):
        item_id = raw.split(":")[-1].strip()
        if item_id:
            return item_id

    parsed = urllib.parse.urlparse(raw)
    host = _host_without_www(parsed.netloc)
    if host in SPOTIFY_SHORT_LINK_HOSTS:
        resolved = _resolve_spotify_short_link(raw)
        if resolved and resolved != raw:
            return _extract_spotify_id(resolved, item_type)

    parts = [part for part in parsed.path.split("/") if part]

    if len(parts) >= 2 and parts[0].lower() == item_type:
        item_id = parts[1].strip()
        if item_id:
            return item_id

    raise ValueError(
        f"Only Spotify {item_type} links are supported for this action. "
        f"Paste a link like https://open.spotify.com/{item_type}/..."
    )


def extract_track_id(value: str) -> str:
    return _extract_spotify_id(value, "track")


def extract_playlist_id(value: str) -> str:
    return _extract_spotify_id(value, "playlist")


def extract_album_id(value: str) -> str:
    return _extract_spotify_id(value, "album")


def _spotify_track_open_url(track_id: str) -> str:
    return SPOTIFY_OPEN_TRACK_URL.format(track_id=track_id)


def _normalize_spotify_track(track: Any, *, fallback_url: str = "") -> Optional[Dict[str, Any]]:
    if not isinstance(track, dict):
        return None

    # Playlist APIs often return wrappers like {"track": {...}}.
    raw_track = track.get("track") if isinstance(track.get("track"), dict) else track
    if not isinstance(raw_track, dict):
        return None

    track_id = str(raw_track.get("id") or "").strip()
    external_urls = raw_track.get("external_urls") if isinstance(raw_track.get("external_urls"), dict) else {}
    open_url = str(external_urls.get("spotify") or raw_track.get("open_url") or fallback_url or "").strip()

    if not track_id and open_url:
        try:
            track_id = extract_track_id(open_url)
        except Exception:
            track_id = ""

    if track_id and not open_url:
        open_url = _spotify_track_open_url(track_id)

    if not track_id and not open_url:
        return None

    artists: List[str] = []
    for artist in raw_track.get("artists", []) or []:
        if isinstance(artist, dict) and artist.get("name"):
            artists.append(str(artist["name"]))
        elif isinstance(artist, str) and artist.strip():
            artists.append(artist.strip())

    album = raw_track.get("album") if isinstance(raw_track.get("album"), dict) else {}
    images = album.get("images") if isinstance(album.get("images"), list) else []
    image_url = ""
    if images and isinstance(images[0], dict):
        image_url = str(images[0].get("url") or "").strip()

    title = str(raw_track.get("name") or "Spotify Track").strip() or "Spotify Track"
    artist_text = ", ".join(artists) if artists else "Spotify"

    try:
        duration_ms = int(raw_track.get("duration_ms") or 0)
    except Exception:
        duration_ms = 0

    return {
        "track_id": track_id,
        "title": title,
        "artists": artist_text,
        "album": str(album.get("name") or "").strip(),
        "duration_ms": duration_ms,
        "explicit": bool(raw_track.get("explicit", raw_track.get("is_explicit", False))),
        "image_url": image_url,
        "open_url": open_url,
        "url": open_url,
        "display_title": f"{title} — {artist_text}" if artist_text else title,
    }


def fetch_track_metadata(track_id: str) -> Dict[str, Any]:
    """Fetch metadata for a single Spotify track with the old scraper path.

    Single links intentionally stay on the existing scraper path.
    """
    track_url = _spotify_track_open_url(track_id)

    client = SpotifyClient()
    try:
        track = client.get_track_info(track_url)
        normalized = _normalize_spotify_track(track, fallback_url=track_url)
        if not normalized:
            raise RuntimeError("Spotify returned no playable track metadata")
        return normalized
    except Exception as e:
        log.error("Spotify single-track metadata error: %s", e)
        raise RuntimeError(f"Failed to fetch Spotify track metadata: {e}")
    finally:
        client.close()


def prepare_spotify_track_metadata(url: str) -> Dict[str, Any]:
    track_id = extract_track_id(url)
    return fetch_track_metadata(track_id)


def _http_get_json(url: str, *, headers: Optional[Dict[str, str]] = None, timeout: int = SPOTIFY_WEB_TIMEOUT_SECONDS) -> Dict[str, Any]:
    request_headers = {
        "User-Agent": SPOTIFY_WEB_USER_AGENT,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        request_headers.update(headers)

    req = urllib.request.Request(url, headers=request_headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        body = response.read().decode("utf-8", "replace")

    parsed = json.loads(body)
    return parsed if isinstance(parsed, dict) else {}



def _http_get_text(url: str, *, headers: Optional[Dict[str, str]] = None, timeout: int = SPOTIFY_WEB_TIMEOUT_SECONDS) -> str:
    request_headers = {
        "User-Agent": SPOTIFY_WEB_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        request_headers.update(headers)

    req = urllib.request.Request(url, headers=request_headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def _nested_values_by_key(value: Any, key: str) -> List[Any]:
    found: List[Any] = []

    def walk(item: Any) -> None:
        if isinstance(item, dict):
            for item_key, item_value in item.items():
                if item_key == key:
                    found.append(item_value)
                walk(item_value)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return found


def _first_nested_value(value: Any, key: str) -> Any:
    found = _nested_values_by_key(value, key)
    return found[0] if found else None


def _spotify_embed_playlist_url(playlist_id: str) -> str:
    return f"https://open.spotify.com/embed/playlist/{urllib.parse.quote(str(playlist_id or '').strip())}"


def _parse_spotify_embed_next_data(html: str) -> Dict[str, Any]:
    match = re.search(
        r"<script[^>]+id=[\"\']__NEXT_DATA__[\"\'][^>]*>(.*?)</script>",
        html or "",
        flags=re.I | re.S,
    )
    if not match:
        return {}

    raw_json = html_lib.unescape(match.group(1) or "").strip()
    if not raw_json:
        return {}

    try:
        parsed = json.loads(raw_json)
    except Exception:
        return {}

    return parsed if isinstance(parsed, dict) else {}


def _coerce_embed_track_list(track_list: Any) -> List[Any]:
    if isinstance(track_list, list):
        return track_list

    if isinstance(track_list, dict):
        for key in ("items", "tracks", "entries"):
            value = track_list.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested_items = value.get("items")
                if isinstance(nested_items, list):
                    return nested_items

    return []


def _image_url_from_embed_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("url", "src"):
            url = str(value.get(key) or "").strip()
            if url:
                return url
    return ""


def _image_from_embed_entity(entity: Any) -> str:
    if not isinstance(entity, dict):
        return ""

    for key in ("images", "coverArt", "visualIdentity", "image", "artwork"):
        value = entity.get(key)
        if isinstance(value, list):
            for image in value:
                url = _image_url_from_embed_value(image)
                if url:
                    return url
        elif isinstance(value, dict):
            for nested_key in ("sources", "items", "images"):
                nested = value.get(nested_key)
                if isinstance(nested, list):
                    for image in nested:
                        url = _image_url_from_embed_value(image)
                        if url:
                            return url
            url = _image_url_from_embed_value(value)
            if url:
                return url
        else:
            url = _image_url_from_embed_value(value)
            if url:
                return url

    return ""


def _artist_text_from_embed_track(track: Dict[str, Any]) -> str:
    for key in ("subtitle", "artist", "artistName", "artistsText", "creator"):
        value = track.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            name = str(value.get("name") or value.get("title") or "").strip()
            if name:
                return name

    artists = track.get("artists")
    if isinstance(artists, list):
        names: List[str] = []
        for artist in artists:
            if isinstance(artist, dict):
                name = str(artist.get("name") or artist.get("title") or "").strip()
                if name:
                    names.append(name)
            elif isinstance(artist, str) and artist.strip():
                names.append(artist.strip())
        if names:
            return ", ".join(names)

    return "Spotify"


def _duration_ms_from_embed_track(track: Dict[str, Any]) -> int:
    for key in ("duration_ms", "durationMs", "duration"):
        try:
            value = int(float(track.get(key) or 0))
        except Exception:
            continue
        if value > 0:
            # Spotify embed trackList duration is usually already milliseconds,
            # but support seconds just in case a different payload is returned.
            return value * 1000 if value < 10000 else value
    return 0


def _normalize_spotify_embed_track(raw_item: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_item, dict):
        return None

    track = raw_item.get("track") if isinstance(raw_item.get("track"), dict) else raw_item
    if not isinstance(track, dict):
        return None

    is_playable = track.get("isPlayable", track.get("is_playable", track.get("playable", True)))
    if is_playable is False:
        return None

    uri = str(track.get("uri") or "").strip()
    track_id = str(track.get("id") or track.get("track_id") or "").strip()
    if not track_id and uri.startswith("spotify:track:"):
        track_id = uri.split(":")[-1].strip()

    open_url = ""
    external_urls = track.get("external_urls") if isinstance(track.get("external_urls"), dict) else {}
    if external_urls:
        open_url = str(external_urls.get("spotify") or "").strip()

    for key in ("url", "href", "shareUrl", "open_url"):
        if not open_url:
            open_url = str(track.get(key) or "").strip()

    if not track_id and open_url:
        try:
            track_id = extract_track_id(open_url)
        except Exception:
            track_id = ""

    if not open_url and track_id:
        open_url = _spotify_track_open_url(track_id)

    if not track_id and not open_url:
        return None

    title = str(track.get("title") or track.get("name") or "Spotify Track").strip() or "Spotify Track"
    artists = _artist_text_from_embed_track(track)
    duration_ms = _duration_ms_from_embed_track(track)

    image_url = ""
    album = track.get("album") if isinstance(track.get("album"), dict) else {}
    if album:
        images = album.get("images") if isinstance(album.get("images"), list) else []
        if images and isinstance(images[0], dict):
            image_url = str(images[0].get("url") or "").strip()

    if not image_url:
        image_url = _image_from_embed_entity(track)

    normalized = {
        "track_id": track_id,
        "id": track_id,
        "title": title,
        "name": title,
        "artists": artists,
        "album": str(album.get("name") or "").strip() if album else "",
        "duration_ms": duration_ms,
        "explicit": bool(track.get("explicit", track.get("isExplicit", False))),
        "image_url": image_url,
        "open_url": open_url,
        "url": open_url,
        "display_title": f"{title} — {artists}" if artists else title,
    }

    return normalized


def _extract_embed_playlist_entity(data: Dict[str, Any]) -> Dict[str, Any]:
    try:
        entity = data["props"]["pageProps"]["state"]["data"]["entity"]
        if isinstance(entity, dict):
            return entity
    except Exception:
        pass

    entity = _first_nested_value(data, "entity")
    return entity if isinstance(entity, dict) else {}


def _spotify_embed_fetch_playlist_info(playlist_url: str) -> Dict[str, Any]:
    cached = _get_cached_collection_info("playlist", playlist_url)
    if cached is not None and isinstance(cached.get("tracks"), list):
        return cached

    playlist_id = extract_playlist_id(playlist_url)
    embed_url = _spotify_embed_playlist_url(playlist_id)

    html = _http_get_text(
        embed_url,
        headers={
            "Referer": "https://open.spotify.com/",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    data = _parse_spotify_embed_next_data(html)
    if not data:
        raise RuntimeError("Spotify embed page did not include __NEXT_DATA__")

    entity = _extract_embed_playlist_entity(data)

    track_list = None
    if isinstance(entity, dict):
        track_list = entity.get("trackList")
    if track_list is None:
        track_list = _first_nested_value(data, "trackList")

    raw_tracks = _coerce_embed_track_list(track_list)
    tracks: List[Dict[str, Any]] = []
    for raw_track in raw_tracks:
        normalized = _normalize_spotify_embed_track(raw_track)
        if normalized:
            tracks.append(normalized)

    name = ""
    owner = ""
    image_url = ""
    if isinstance(entity, dict):
        name = str(entity.get("name") or entity.get("title") or "").strip()
        owner_value = entity.get("owner") or entity.get("creator") or entity.get("profile")
        if isinstance(owner_value, dict):
            owner = str(owner_value.get("display_name") or owner_value.get("name") or owner_value.get("title") or owner_value.get("id") or "").strip()
        elif isinstance(owner_value, str):
            owner = owner_value.strip()
        image_url = _image_from_embed_entity(entity)

    info = {
        "name": name or "Spotify Playlist",
        "owner": owner,
        "images": [{"url": image_url}] if image_url else [],
        "tracks": tracks,
        "total_tracks": len(tracks),
        "open_url": SPOTIFY_OPEN_PLAYLIST_URL.format(playlist_id=playlist_id),
        "type": "playlist",
        "_source": "embed",
    }
    _set_cached_collection_info("playlist", playlist_url, info)
    return info


def _spotify_embed_fetch_playlist_tracks(playlist_url: str, limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, Any]]:
    info = _spotify_embed_fetch_playlist_info(playlist_url)
    tracks = info.get("tracks") if isinstance(info, dict) else []
    if not isinstance(tracks, list):
        return []

    safe_offset = max(0, int(offset or 0))
    safe_limit = None if limit is None else max(0, int(limit or 0))
    sliced = tracks[safe_offset:] if safe_offset else list(tracks)
    if safe_limit is not None:
        sliced = sliced[:safe_limit]

    total = len(tracks)
    result: List[Dict[str, Any]] = []
    for track in sliced:
        if not isinstance(track, dict):
            continue
        copied = dict(track)
        copied["spotify_collection_total"] = total
        copied["total_tracks"] = total
        result.append(copied)
    return result

def _call_client_method(client: SpotifyClient, method_name: str, url: str, *, limit: Optional[int] = None, offset: int = 0) -> Any:
    method = getattr(client, method_name, None)
    if not callable(method):
        raise RuntimeError(f"SpotifyClient does not support {method_name}")

    # spotify_scraper versions differ. Try paginated keyword args first, then
    # positional variants, and finally fetch-all + local slicing.
    if limit is not None:
        call_attempts = [
            lambda: method(url, limit=limit, offset=offset),
            lambda: method(url, limit, offset),
            lambda: method(url, limit=limit),
        ]
    else:
        call_attempts = []

    call_attempts.append(lambda: method(url))

    last_error: Optional[Exception] = None
    for call in call_attempts:
        try:
            return call()
        except TypeError as e:
            last_error = e
            continue

    if last_error:
        raise last_error
    raise RuntimeError(f"SpotifyClient call failed for {method_name}")


def _list_from_spotify_response(response: Any) -> List[Any]:
    if isinstance(response, list):
        return response

    if not isinstance(response, dict):
        return []

    for key in ("items", "tracks"):
        value = response.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict) and isinstance(value.get("items"), list):
            return value.get("items") or []

    return []


def _total_from_spotify_response(response: Any, fallback: int = 0) -> int:
    if isinstance(response, dict):
        for key in ("total", "total_tracks", "track_count"):
            try:
                value = int(response.get(key) or 0)
            except Exception:
                value = 0
            if value > 0:
                return value

        tracks = response.get("tracks")
        if isinstance(tracks, dict):
            try:
                value = int(tracks.get("total") or tracks.get("total_tracks") or 0)
            except Exception:
                value = 0
            if value > 0:
                return value
            items = tracks.get("items")
            if isinstance(items, list) and items:
                return len(items)
        elif isinstance(tracks, list) and tracks:
            return len(tracks)

        items = response.get("items")
        if isinstance(items, list) and items:
            return len(items)

    return max(0, int(fallback or 0))

def _normalize_track_list(raw_tracks: Any, *, limit: Optional[int], offset: int) -> List[Dict[str, Any]]:
    raw_items = _list_from_spotify_response(raw_tracks)

    # If the client ignored limit/offset and returned everything, slice locally.
    safe_offset = max(0, int(offset or 0))
    if safe_offset and len(raw_items) > safe_offset:
        raw_items = raw_items[safe_offset:]
    if limit is not None:
        raw_items = raw_items[:max(0, int(limit or 0))]

    result: List[Dict[str, Any]] = []
    for item in raw_items:
        normalized = _normalize_spotify_track(item)
        if normalized:
            result.append(normalized)
    return result


def _image_from_collection(info: Dict[str, Any]) -> str:
    images = info.get("images") if isinstance(info.get("images"), list) else []
    if images and isinstance(images[0], dict):
        return str(images[0].get("url") or "").strip()
    return ""


def _owner_from_playlist_info(info: Dict[str, Any]) -> str:
    owner = info.get("owner")
    if isinstance(owner, dict):
        return str(owner.get("display_name") or owner.get("id") or "").strip()
    return str(owner or "").strip()


def _collection_cache_key(collection_type: str, collection_url: str) -> str:
    return f"{collection_type}:{str(collection_url or '').strip()}"


def _get_cached_collection_info(collection_type: str, collection_url: str) -> Optional[Dict[str, Any]]:
    key = _collection_cache_key(collection_type, collection_url)
    cached = _COLLECTION_INFO_CACHE.get(key)
    if not isinstance(cached, dict):
        return None
    cached_at = float(_COLLECTION_INFO_CACHE_TIME.get(key) or 0.0)
    if time.time() - cached_at > COLLECTION_INFO_CACHE_SECONDS:
        _COLLECTION_INFO_CACHE.pop(key, None)
        _COLLECTION_INFO_CACHE_TIME.pop(key, None)
        return None
    return dict(cached)


def _set_cached_collection_info(collection_type: str, collection_url: str, info: Dict[str, Any]) -> None:
    if not isinstance(info, dict):
        return
    key = _collection_cache_key(collection_type, collection_url)
    _COLLECTION_INFO_CACHE[key] = dict(info)
    _COLLECTION_INFO_CACHE_TIME[key] = time.time()


def _get_collection_info_via_client(collection_type: str, collection_url: str) -> Dict[str, Any]:
    cached = _get_cached_collection_info(collection_type, collection_url)
    if cached is not None:
        return cached

    client = SpotifyClient()
    try:
        if collection_type == "album":
            raw = _call_client_method(client, "get_album_info", collection_url)
        else:
            raw = _call_client_method(client, "get_playlist_info", collection_url)
        info = raw if isinstance(raw, dict) else {}
        _set_cached_collection_info(collection_type, collection_url, info)
        return dict(info)
    finally:
        client.close()



def fetch_playlist_tracks(playlist_url: str, limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, Any]]:
    embed_error = ""
    try:
        tracks = _spotify_embed_fetch_playlist_tracks(playlist_url, limit=limit, offset=offset)
        if tracks:
            return tracks
        embed_error = "Spotify embed returned no playlist tracks"
        log.warning("%s; trying scraper fallback", embed_error)
    except Exception as e:
        embed_error = str(e)
        log.warning("Spotify embed playlist path failed; trying scraper fallback: %s", e)

    try:
        response = _get_collection_info_via_client("playlist", playlist_url)
        tracks = _normalize_track_list(response, limit=limit, offset=offset)
        if tracks:
            return tracks
        raise RuntimeError("spotify_scraper returned no playlist track objects")
    except Exception as e:
        log.error("Spotify playlist tracks error: embed=%s; scraper=%s", embed_error, e)
        raise RuntimeError(f"Failed to fetch Spotify playlist tracks: {embed_error or e}")


def fetch_album_tracks(album_url: str, limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, Any]]:
    try:
        response = _get_collection_info_via_client("album", album_url)
        tracks = _normalize_track_list(response, limit=limit, offset=offset)

        album_name = str(response.get("name") or "").strip() if isinstance(response, dict) else ""
        image_url = _image_from_collection(response) if isinstance(response, dict) else ""
        for track in tracks:
            if album_name and not track.get("album"):
                track["album"] = album_name
            if image_url and not track.get("image_url"):
                track["image_url"] = image_url
        if tracks:
            return tracks
        raise RuntimeError("spotify_scraper returned no album track objects")
    except Exception as e:
        log.error("Spotify album tracks error: scraper=%s", e)
        raise RuntimeError(f"Failed to fetch Spotify album tracks: {e}")


def get_playlist_metadata(playlist_url: str) -> Dict[str, Any]:
    embed_error = ""
    try:
        info = _spotify_embed_fetch_playlist_info(playlist_url)
        total = _total_from_spotify_response(info, len(_list_from_spotify_response(info)))
        return {
            "name": str(info.get("name") or "Spotify Playlist").strip() or "Spotify Playlist",
            "total_tracks": total,
            "owner": _owner_from_playlist_info(info),
            "image_url": _image_from_collection(info),
            "open_url": playlist_url,
            "type": "playlist",
        }
    except Exception as e:
        embed_error = str(e)
        log.warning("Spotify embed playlist metadata failed; trying scraper fallback: %s", e)

    try:
        info = _get_collection_info_via_client("playlist", playlist_url)
        total = _total_from_spotify_response(info, len(_list_from_spotify_response(info)))
        if total > 0 or str(info.get("name") or "").strip():
            return {
                "name": str(info.get("name") or "Spotify Playlist").strip() or "Spotify Playlist",
                "total_tracks": total,
                "owner": _owner_from_playlist_info(info),
                "image_url": _image_from_collection(info),
                "open_url": playlist_url,
                "type": "playlist",
            }
        raise RuntimeError("spotify_scraper returned empty playlist metadata")
    except Exception as e:
        log.error("Spotify playlist metadata error: embed=%s; scraper=%s", embed_error, e)
        raise RuntimeError(f"Failed to fetch Spotify playlist metadata: {embed_error or e}")


def get_album_metadata(album_url: str) -> Dict[str, Any]:
    try:
        info = _get_collection_info_via_client("album", album_url)
        total = _total_from_spotify_response(info, len(_list_from_spotify_response(info)))

        artists = []
        for artist in info.get("artists", []) or []:
            if isinstance(artist, dict) and artist.get("name"):
                artists.append(str(artist["name"]))
            elif isinstance(artist, str) and artist.strip():
                artists.append(artist.strip())

        if total > 0 or str(info.get("name") or "").strip():
            return {
                "name": str(info.get("name") or "Spotify Album").strip() or "Spotify Album",
                "total_tracks": total,
                "owner": ", ".join(artists),
                "image_url": _image_from_collection(info),
                "open_url": album_url,
                "type": "album",
            }
        raise RuntimeError("spotify_scraper returned empty album metadata")
    except Exception as e:
        log.error("Spotify album metadata error: scraper=%s", e)
        raise RuntimeError(f"Failed to fetch Spotify album metadata: {e}")

def fetch_collection_tracks(collection_url: str, limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, Any]]:
    if is_spotify_album_url(collection_url):
        return fetch_album_tracks(collection_url, limit=limit, offset=offset)
    return fetch_playlist_tracks(collection_url, limit=limit, offset=offset)


def get_collection_metadata(collection_url: str) -> Dict[str, Any]:
    if is_spotify_album_url(collection_url):
        return get_album_metadata(collection_url)
    return get_playlist_metadata(collection_url)



def _find_firefox_executable() -> str:
    """Find Firefox for Linux Spotify playback.

    Set SPOTIFY_BROWSER to a custom Firefox-compatible executable if needed.
    """
    candidates = [
        os.getenv("SPOTIFY_BROWSER", ""),
        shutil.which("firefox"),
        shutil.which("firefox-esr"),
        shutil.which("firefox-bin"),
        "/usr/bin/firefox",
        "/snap/bin/firefox",
        "/var/lib/flatpak/exports/bin/org.mozilla.firefox",
        os.path.expanduser("~/.local/share/flatpak/exports/bin/org.mozilla.firefox"),
    ]

    for item in candidates:
        if not item:
            continue
        item = str(item).strip()
        p = Path(item)
        if p.exists() or shutil.which(item):
            return str(p if p.exists() else item)

    raise RuntimeError("Firefox was not found. Install Firefox or set SPOTIFY_BROWSER=/path/to/firefox.")


def _spotify_firefox_profile_dir() -> Path:
    """Dedicated persistent Firefox profile for Spotify.

    The first time this opens, log into Spotify once in the Firefox window. The
    profile is kept so future queued tracks can keep using that login.
    """
    override = os.getenv("SPOTIFY_FIREFOX_PROFILE", "").strip()
    if override:
        profile_dir = Path(override).expanduser()
    else:
        profile_dir = Path.cwd() / setting("SPOTIFY_DEFAULT_PROFILE")

    profile_dir.mkdir(parents=True, exist_ok=True)
    return profile_dir


def _open_spotify_in_firefox(url: str, auto_close_after_ms: int = 0) -> Dict[str, Any]:
    firefox = _find_firefox_executable()
    profile_dir = _spotify_firefox_profile_dir()

    cmd = [
        firefox,
        "--no-remote",
        "--new-instance",
        "--profile",
        str(profile_dir),
        "--new-window",
        url,
    ]

    launcher_proc = None
    try:
        launcher_proc = subprocess.Popen(
            cmd,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log.info("Using configured Spotify browser profile")

        browser_info: Dict[str, Any] = {
            "browser": "firefox",
            "platform": "linux",
            "launcher_proc": launcher_proc,
            "pid": launcher_proc.pid,
            "profile_dir": str(profile_dir),
        }

        if auto_close_after_ms > 0:
            def close_later() -> None:
                time.sleep(auto_close_after_ms / 1000.0)
                close_spotify_browser(browser_info)
                log.info("Auto-closed Firefox browser after %.1fs", auto_close_after_ms / 1000.0)

            threading.Thread(target=close_later, daemon=True).start()

        return browser_info
    except Exception as e:
        if launcher_proc and launcher_proc.poll() is None:
            try:
                launcher_proc.terminate()
            except Exception:
                pass
        raise RuntimeError(f"Could not open Spotify in Firefox: {e}") from e


def _close_spotify_firefox_browser(browser_info: Optional[Dict[str, Any]]) -> None:
    if not browser_info:
        return

    proc = browser_info.get("launcher_proc")
    pid = None
    try:
        pid = int(browser_info.get("pid") or (proc.pid if proc else 0) or 0)
    except Exception:
        pid = None

    if proc is not None and proc.poll() is not None:
        return

    # Because Firefox was launched with start_new_session=True, killing the
    # process group closes only the bot's dedicated Spotify Firefox instance.
    if pid:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            log.info("Terminated Spotify Firefox process group (PID %s)", pid)
        except Exception as e:
            log.debug("Firefox SIGTERM failed: %s", e)

    if proc is not None:
        try:
            proc.wait(timeout=5)
            return
        except Exception:
            pass

    if pid:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            log.info("Killed Spotify Firefox process group (PID %s)", pid)
        except Exception as e:
            log.debug("Firefox SIGKILL failed: %s", e)

    if proc is not None:
        try:
            proc.kill()
        except Exception:
            pass

def _find_edge_executable() -> str:
    candidates = [
        shutil.which("msedge"),
        shutil.which("msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
    ]

    for item in candidates:
        if not item:
            continue
        p = Path(item)
        if p.exists() or shutil.which(item):
            return str(p if p.exists() else item)

    raise RuntimeError("Microsoft Edge was not found. Install Edge or add msedge.exe to PATH.")


def _resize_window_corner(hwnd: int) -> None:
    """Resize to 100x30 and move to bottom‑right corner."""
    try:
        import ctypes
        user32 = ctypes.windll.user32

        screen_width = user32.GetSystemMetrics(0)
        screen_height = user32.GetSystemMetrics(1)

        width = 100
        height = 30
        taskbar_margin = 50
        x = screen_width - width - 70
        y = screen_height - height - taskbar_margin
        x = max(0, x)
        y = max(0, y)

        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010

        user32.SetWindowPos(hwnd, None, x, y, width, height, SWP_NOZORDER | SWP_NOACTIVATE)
        log.debug("Resized Edge window to %dx%d at (%d, %d)", width, height, x, y)
    except Exception as e:
        log.warning(f"Could not resize Edge window: {e}")


def _get_process_id_from_hwnd(hwnd: int) -> Optional[int]:
    """Retrieve the process ID that owns the window handle."""
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value if pid.value else None
    except Exception:
        return None


def _enum_edge_spotify_windows() -> Dict[int, str]:
    """Return visible Edge/Spotify-like window handles and titles.

    The old code grabbed the first visible title containing "spotify" or "edge".
    If an old paused Spotify app window was still present, the next playback
    could attach cleanup to the wrong window. This snapshot lets us prefer the
    new window created by the current launch.
    """
    windows: Dict[int, str] = {}
    try:
        import ctypes
        user32 = ctypes.windll.user32
        EnumWindows = user32.EnumWindows
        GetWindowTextW = user32.GetWindowTextW
        GetWindowTextLengthW = user32.GetWindowTextLengthW
        IsWindowVisible = user32.IsWindowVisible

        def enum_callback(hwnd_candidate, lparam):
            try:
                if not IsWindowVisible(hwnd_candidate):
                    return True
                length = GetWindowTextLengthW(hwnd_candidate)
                if length == 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                GetWindowTextW(hwnd_candidate, buf, length + 1)
                title = str(buf.value or "").strip()
                lowered = title.lower()
                if "spotify" in lowered or "edge" in lowered:
                    windows[int(hwnd_candidate)] = title
            except Exception:
                pass
            return True

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        enum_func = WNDENUMPROC(enum_callback)
        EnumWindows(enum_func, 0)
    except Exception:
        pass
    return windows


def _is_window_alive(hwnd: int) -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.user32.IsWindow(int(hwnd)))
    except Exception:
        return False


def _close_window_handle(hwnd: int, wait_seconds: float = 2.0) -> bool:
    """Ask a specific Edge app window to close before falling back to process kill."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        WM_CLOSE = 0x0010
        user32.PostMessageW(int(hwnd), WM_CLOSE, 0, 0)
        deadline = time.time() + max(0.1, float(wait_seconds or 0.1))
        while time.time() < deadline:
            if not _is_window_alive(hwnd):
                return True
            time.sleep(0.05)
        return not _is_window_alive(hwnd)
    except Exception as e:
        log.debug("Could not close Edge window handle %s: %s", hwnd, e)
        return False


def _terminate_process(pid: int) -> bool:
    """Terminate a process by PID using ctypes, fallback to taskkill."""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        PROCESS_TERMINATE = 0x0001
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if handle:
            result = kernel32.TerminateProcess(handle, 0)
            kernel32.CloseHandle(handle)
            if result:
                log.info(f"Terminated PID {pid} via ctypes")
                return True
    except Exception as e:
        log.warning(f"ctypes termination failed: {e}")

    # Fallback to taskkill
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
        log.info(f"Terminated PID {pid} via taskkill")
        return True
    except Exception as e:
        log.warning(f"taskkill failed: {e}")
    return False


def open_spotify_in_edge_minimized(url: str, auto_close_after_ms: int = 0) -> Dict[str, Any]:
    """Open Spotify playback in the correct browser for the current OS.

    Function name stays the same so the rest of the bot does not change:
    - Windows: Microsoft Edge app window, original behavior.
    - Linux: Firefox with a dedicated persistent Spotify profile.
    """
    if IS_LINUX:
        return _open_spotify_in_firefox(url, auto_close_after_ms=auto_close_after_ms)

    edge = _find_edge_executable()
    cmd = [edge, "--new-window", f"--app={url}"]

    launcher_proc = None
    actual_pid = None
    hwnd = None
    before_windows = _enum_edge_spotify_windows()
    before_hwnds = set(before_windows.keys())

    try:
        launcher_proc = subprocess.Popen(cmd)
        log.debug(f"Launched Edge with PID {launcher_proc.pid}")

        # Find the newly-created Edge/Spotify app window, not an old paused one.
        for _ in range(30):
            time.sleep(0.1)
            windows = _enum_edge_spotify_windows()
            new_candidates = [candidate for candidate in windows if candidate not in before_hwnds]
            spotify_candidates = [candidate for candidate, title in windows.items() if "spotify" in title.lower()]

            if new_candidates:
                # Prefer a new Spotify-titled window, otherwise any new Edge app window.
                new_spotify = [candidate for candidate in new_candidates if "spotify" in windows.get(candidate, "").lower()]
                hwnd = new_spotify[0] if new_spotify else new_candidates[0]
                break

            if spotify_candidates and hwnd is None:
                # Last resort: only use an existing Spotify window if no new one appears.
                hwnd = spotify_candidates[0]

        if hwnd is not None:
            _resize_window_corner(hwnd)
            actual_pid = _get_process_id_from_hwnd(hwnd)
            if actual_pid:
                log.info(f"Captured Edge Spotify window PID: {actual_pid} (HWND {hwnd})")
            else:
                log.warning("Could not get PID from Spotify Edge window handle")
        else:
            log.warning("Could not find Edge Spotify window; audio may still play but cleanup may be limited.")

        # Optional auto-close (only if requested, but core normally owns closing)
        if auto_close_after_ms > 0:
            def close_later():
                time.sleep(auto_close_after_ms / 1000.0)
                close_spotify_browser({
                    "browser": "edge",
                    "platform": "windows",
                    "launcher_proc": launcher_proc,
                    "actual_pid": actual_pid,
                    "hwnd": hwnd,
                })
                log.info(f"Auto-closed Edge browser after {auto_close_after_ms/1000}s")
            threading.Thread(target=close_later, daemon=True).start()

        return {
            "browser": "edge",
            "platform": "windows",
            "launcher_proc": launcher_proc,
            "actual_pid": actual_pid,
            "hwnd": hwnd,
        }
    except Exception as e:
        if launcher_proc and launcher_proc.poll() is None:
            launcher_proc.terminate()
        raise RuntimeError(f"Could not open Spotify in Edge: {e}") from e

def close_spotify_browser(browser_info: Optional[Dict[str, Any]]) -> None:
    if not browser_info:
        return

    if str(browser_info.get("browser") or "").lower() == "firefox" or str(browser_info.get("platform") or "").lower() == "linux":
        _close_spotify_firefox_browser(browser_info)
        return

    launcher_proc = browser_info.get("launcher_proc")
    actual_pid = browser_info.get("actual_pid")
    hwnd = browser_info.get("hwnd")

    closed_window = False
    if hwnd:
        try:
            closed_window = _close_window_handle(int(hwnd), wait_seconds=2.0)
            if closed_window:
                log.info(f"Closed Spotify Edge app window (HWND {hwnd})")
        except Exception as e:
            log.debug("Spotify HWND close failed: %s", e)

    # Give Edge a brief moment to tear down audio after the app window closes.
    if closed_window:
        time.sleep(0.25)

    # Kill the launcher tree first if it is still alive. This is safer than only
    # killing actual_pid because Edge can spawn/render through child processes.
    if launcher_proc and launcher_proc.poll() is None:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(launcher_proc.pid)], capture_output=True, check=False)
            log.info(f"Terminated Spotify Edge launcher process tree (PID {launcher_proc.pid})")
        except Exception as e:
            log.warning(f"Failed to kill Spotify Edge launcher tree: {e}")
            try:
                launcher_proc.terminate()
                launcher_proc.wait(timeout=5)
            except Exception:
                try:
                    launcher_proc.kill()
                except Exception:
                    pass

    # Final fallback: terminate the window owner process if the HWND still exists
    # or if there was no HWND. This prevents old paused app windows from surviving
    # into the next queued song.
    if actual_pid is not None:
        should_kill_pid = True
        if hwnd and closed_window and not _is_window_alive(int(hwnd)):
            # WM_CLOSE worked; avoid killing a shared Edge process unnecessarily.
            should_kill_pid = False
        if should_kill_pid:
            if _terminate_process(int(actual_pid)):
                log.info(f"Closed Spotify browser process (PID {actual_pid})")


def prepare_spotify_track(url: str) -> Dict[str, Any]:
    return prepare_spotify_track_metadata(url)
