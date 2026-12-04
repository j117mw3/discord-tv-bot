from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

try:
    from . import yt
except ImportError:
    import yt  # type: ignore

STREAM_SOURCE_DIRECT = yt.STREAM_SOURCE_DIRECT
STREAM_SOURCE_YOUTUBE = yt.STREAM_SOURCE_YOUTUBE
YOUTUBE_MAX_HEIGHT = yt.YOUTUBE_MAX_HEIGHT
YOUTUBE_FALLBACK_HEIGHT = yt.YOUTUBE_FALLBACK_HEIGHT
YOUTUBE_FORMAT_SELECTOR_1080 = yt.YOUTUBE_FORMAT_SELECTOR_1080
YOUTUBE_FORMAT_SORT_1080 = yt.YOUTUBE_FORMAT_SORT_1080


def is_youtube_url(url: str) -> bool:
    return yt.is_youtube_url(url)


def is_youtube_playlist_url(url: str) -> bool:
    return yt.is_youtube_playlist_url(url)


def extract_youtube_playlist_id(url: str) -> str:
    return yt.extract_youtube_playlist_id(url)


def normalize_youtube_playlist_url(url: str) -> str:
    return yt.normalize_youtube_playlist_url(url)


def get_youtube_playlist_items(
    url: str,
    *,
    max_items: int = 3,
    start_index: int = 1,
) -> List[Dict[str, str]]:
    return yt.get_youtube_playlist_items(
        url,
        max_items=max_items,
        start_index=start_index,
    )


def get_ytdlp_auth_status() -> Dict[str, str]:
    return yt.get_ytdlp_auth_status()


def get_ytdlp_runtime_status() -> Dict[str, Any]:
    return yt.get_ytdlp_runtime_status()


def get_ytdlp_version() -> str:
    return yt.get_ytdlp_version()


def get_youtube_stdout_stream_commands(url: str) -> List[Tuple[str, List[str]]]:
    return yt.get_youtube_stdout_stream_commands(url)


def is_youtube_auth_error(value: Any) -> bool:
    return yt.is_youtube_auth_error(value)


def clear_youtube_metadata_cache() -> None:
    yt.clear_youtube_metadata_cache()


def get_youtube_metadata(url: str) -> Dict[str, str]:
    return yt.get_youtube_metadata(url)


def _run_ytdlp_get_urls(
    url: str,
    *,
    format_selector: str,
    sort_selector: Optional[str] = None,
) -> Tuple[List[str], str]:
    return yt._run_ytdlp_get_urls(  # noqa: SLF001 - intentional package facade
        url,
        format_selector=format_selector,
        sort_selector=sort_selector,
    )


def _merge_metadata(
    existing: Optional[Dict[str, str]],
    resolved: Optional[Dict[str, str]],
) -> Dict[str, str]:
    metadata: Dict[str, str] = {}
    if isinstance(existing, dict):
        metadata.update(
            {
                str(key): str(value)
                for key, value in existing.items()
                if str(value or "").strip()
            }
        )
    if isinstance(resolved, dict):
        metadata.update(
            {
                str(key): str(value)
                for key, value in resolved.items()
                if str(value or "").strip()
            }
        )
    return metadata


def resolve_stream_url_hls_recovery(
    url: str,
    existing_metadata: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Optional[str], Dict[str, str]]:
    """Last-resort web_safari HLS recovery after direct GoogleVideo 403s."""
    video_url, audio_url, resolved_metadata = yt.resolve_youtube_stream_hls_recovery(url)
    metadata = _merge_metadata(existing_metadata, resolved_metadata)
    return video_url, STREAM_SOURCE_YOUTUBE, audio_url, metadata


def resolve_stream_url_pot_cookie_recovery(
    url: str,
    existing_metadata: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Optional[str], Dict[str, str]]:
    """Targeted YouTube recovery used only after FFmpeg rejects resolved URLs."""
    video_url, audio_url, resolved_metadata = yt.resolve_youtube_stream_pot_cookie_recovery(url)
    metadata = _merge_metadata(existing_metadata, resolved_metadata)
    return video_url, STREAM_SOURCE_YOUTUBE, audio_url, metadata


def resolve_youtube_stream_url(url: str) -> Tuple[str, Optional[str]]:
    """Resolve one YouTube video using yt.py's single 1080p-capped request."""
    video_url, audio_url, _metadata = yt.resolve_youtube_stream(url)
    return video_url, audio_url


def extract_playback_http_headers(metadata: Optional[Dict[str, str]]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Decode the selected-format request headers carried by yt.py metadata."""
    metadata = metadata if isinstance(metadata, dict) else {}

    def decode(key: str) -> Dict[str, str]:
        raw = str(metadata.get(key) or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except Exception:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {
            str(name): str(value)
            for name, value in parsed.items()
            if str(name or "").strip() and str(value or "").strip()
        }

    video_headers = decode("_video_http_headers_json")
    audio_headers = decode("_audio_http_headers_json")
    if not audio_headers and video_headers:
        audio_headers = dict(video_headers)
    return video_headers, audio_headers


def resolve_stream_url(
    url: str,
    source_type: str = "",
    existing_metadata: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Optional[str], Dict[str, str]]:
    normalized_type = str(source_type or "").strip().lower()
    if normalized_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE}:
        normalized_type = STREAM_SOURCE_YOUTUBE if is_youtube_url(url) else STREAM_SOURCE_DIRECT

    if normalized_type != STREAM_SOURCE_YOUTUBE:
        return url, STREAM_SOURCE_DIRECT, None, {}

    video_url, audio_url, resolved_metadata = yt.resolve_youtube_stream(url)
    metadata = _merge_metadata(existing_metadata, resolved_metadata)
    return video_url, STREAM_SOURCE_YOUTUBE, audio_url, metadata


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
    return (
        resolved_url,
        resolved_source_type,
        resolved_audio_url,
        dict(metadata) if isinstance(metadata, dict) else {},
    )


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
    item.pop("prefetch_error", None)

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
    item.pop("resolved_stream_url", None)
    item.pop("resolved_stream_source_type", None)
    item.pop("resolved_audio_url", None)
    item.pop("resolved_stream_metadata", None)
    return True
