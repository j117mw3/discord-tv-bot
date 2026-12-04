from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

try:
    from . import yt
except ImportError:
    import yt  # type: ignore

log = logging.getLogger("tv_bot")

STREAM_SOURCE_DIRECT = "direct"
STREAM_SOURCE_YOUTUBE = "youtube"
YOUTUBE_MAX_HEIGHT = int(getattr(yt, "YOUTUBE_MAX_HEIGHT", 1080))
YOUTUBE_FALLBACK_HEIGHT = int(getattr(yt, "YOUTUBE_FALLBACK_HEIGHT", 720))
YOUTUBE_FORMAT_SELECTOR_1080 = getattr(
    yt,
    "YOUTUBE_FORMAT_SELECTOR_1080",
    (
        f"bestvideo*[height={YOUTUBE_MAX_HEIGHT}]+bestaudio/"
        f"best*[vcodec!=none][acodec!=none][height={YOUTUBE_MAX_HEIGHT}]/"
        f"bestvideo*[height<={YOUTUBE_MAX_HEIGHT}]+bestaudio/"
        f"best*[vcodec!=none][acodec!=none][height<={YOUTUBE_MAX_HEIGHT}]/"
        f"best[height<={YOUTUBE_MAX_HEIGHT}]"
    ),
)
YOUTUBE_FORMAT_SORT_1080 = getattr(yt, "YOUTUBE_FORMAT_SORT_1080", f"res:{YOUTUBE_MAX_HEIGHT},ext:mp4:m4a")


def is_youtube_url(url: str) -> bool:
    return yt.is_youtube_url(url)


def is_youtube_playlist_url(url: str) -> bool:
    checker = getattr(yt, "is_youtube_playlist_url", None)
    if callable(checker):
        return bool(checker(url))
    return False


def extract_youtube_playlist_id(url: str) -> str:
    extractor = getattr(yt, "extract_youtube_playlist_id", None)
    if callable(extractor):
        return str(extractor(url) or "").strip()
    return ""


def normalize_youtube_playlist_url(url: str) -> str:
    normalizer = getattr(yt, "normalize_youtube_playlist_url", None)
    if callable(normalizer):
        return str(normalizer(url) or "").strip()
    return str(url or "").strip()


def get_youtube_playlist_items(
    url: str,
    *,
    max_items: int = 3,
    start_index: int = 1,
) -> List[Dict[str, str]]:
    getter = getattr(yt, "get_youtube_playlist_items", None)
    if callable(getter):
        return getter(url, max_items=max_items, start_index=start_index)
    return []


def get_ytdlp_auth_status() -> Dict[str, str]:
    getter = getattr(yt, "get_ytdlp_auth_status", None)
    if callable(getter):
        return getter()
    return {"needed": "no", "last_error": "", "last_cookie_source": ""}


def get_youtube_metadata(url: str) -> Dict[str, str]:
    getter = getattr(yt, "get_youtube_metadata", None)
    if callable(getter):
        return getter(url)
    return {}


def _run_ytdlp_get_urls(
    url: str,
    *,
    format_selector: str,
    sort_selector: Optional[str] = None,
) -> Tuple[List[str], str]:
    runner = getattr(yt, "_run_ytdlp_get_urls", None)
    if not callable(runner):
        raise RuntimeError("yt.py does not expose _run_ytdlp_get_urls")
    return runner(url, format_selector=format_selector, sort_selector=sort_selector)


def _first_video_audio_pair(lines: List[str]) -> Tuple[str, Optional[str]]:
    if len(lines) >= 2:
        return lines[0], lines[1]
    return lines[0], None


def _merge_metadata(existing: Optional[Dict[str, str]], resolved: Optional[Dict[str, str]]) -> Dict[str, str]:
    metadata: Dict[str, str] = {}
    if isinstance(existing, dict):
        metadata.update({str(k): str(v) for k, v in existing.items() if str(v or "").strip()})
    if isinstance(resolved, dict):
        metadata.update({str(k): str(v) for k, v in resolved.items() if str(v or "").strip()})
    return metadata


def resolve_youtube_stream_url(url: str) -> Tuple[str, Optional[str]]:
    """Resolve YouTube with one yt-dlp request, capped at 1080p."""
    resolver = getattr(yt, "resolve_youtube_stream", None)
    if callable(resolver):
        video_url, audio_url, _metadata = resolver(url)
        return video_url, audio_url

    lines, err = _run_ytdlp_get_urls(
        url,
        format_selector=YOUTUBE_FORMAT_SELECTOR_1080,
        sort_selector=YOUTUBE_FORMAT_SORT_1080,
    )
    if lines:
        log.info("YouTube resolved with single 1080p-capped selector")
        return _first_video_audio_pair(lines)

    raise RuntimeError(err or "No playable URL found")


def resolve_stream_url(
    url: str,
    source_type: str = "",
    existing_metadata: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Optional[str], Dict[str, str]]:
    normalized_type = (source_type or "").strip().lower()
    if normalized_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE}:
        normalized_type = STREAM_SOURCE_YOUTUBE if is_youtube_url(url) else STREAM_SOURCE_DIRECT

    if normalized_type == STREAM_SOURCE_YOUTUBE:
        # Playlist expansion is handled by ui.py/core.py in small rolling slices.
        # This should resolve only the single video URL it is given. If yt.py has
        # the JSON resolver, stream URLs and metadata come from one yt-dlp call.
        resolver = getattr(yt, "resolve_youtube_stream", None)
        if callable(resolver):
            video_url, audio_url, resolved_metadata = resolver(url)
            metadata = _merge_metadata(existing_metadata, resolved_metadata)
        else:
            video_url, audio_url = resolve_youtube_stream_url(url)
            metadata = dict(existing_metadata) if isinstance(existing_metadata, dict) else {}
            if not metadata:
                metadata = get_youtube_metadata(url)
        return video_url, STREAM_SOURCE_YOUTUBE, audio_url, metadata

    return url, STREAM_SOURCE_DIRECT, None, {}


def consume_prefetched_stream_data(
    item: Dict[str, Any],
    *,
    default_source_type: str = STREAM_SOURCE_DIRECT,
) -> Optional[Tuple[str, str, Optional[str], Dict[str, str]]]:
    resolved_url = str(item.get("resolved_stream_url") or "").strip()
    if not resolved_url:
        return None

    resolved_source_type = str(
        item.get("resolved_stream_source_type")
        or item.get("stream_source_type")
        or default_source_type
    ).strip().lower()

    resolved_audio_url = str(item.get("resolved_audio_url") or "").strip() or None

    metadata = item.get("resolved_stream_metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    return resolved_url, resolved_source_type, resolved_audio_url, dict(metadata)


def apply_prefetched_stream_result_to_item(
    item: Dict[str, Any],
    resolved: Tuple[str, str, Optional[str], Dict[str, str]],
) -> bool:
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

    return True


def apply_prefetch_error_to_item(item: Dict[str, Any], error_text: str) -> bool:
    item["prefetch_status"] = "error"
    item["prefetch_error"] = str(error_text or "Unknown yt-dlp error")[:500]
    return True
