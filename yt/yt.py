from __future__ import annotations

import importlib.util
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("tv_bot")

STREAM_SOURCE_DIRECT = "direct"
STREAM_SOURCE_YOUTUBE = "youtube"
YTDLP_TIMEOUT_SECONDS = 45
YOUTUBE_MAX_HEIGHT = 1080
YOUTUBE_FALLBACK_HEIGHT = 720
LAST_YTDLP_AUTH_ERROR = ""
LAST_YTDLP_COOKIE_SOURCE = ""
YTDLP_AUTH_NEEDED = False
YTDLP_COOKIES_TXT_CANDIDATES = [
    "cookies.txt",
]
YTDLP_LOGGED_COOKIES_FILE = ""
_youtube_metadata_cache: Dict[str, Dict[str, str]] = {}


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


def is_youtube_playlist_url(url: str) -> bool:
    """Return True for YouTube URLs that point at a playlist/list."""
    if not is_youtube_url(url):
        return False

    try:
        parsed = urlparse(url.strip())
        path = (parsed.path or "").lower()
        query = parse_qs(parsed.query or "")
    except Exception:
        return False

    if "list" in query and any(str(v).strip() for vals in query.get("list", []) for v in vals):
        return True

    return path in {"/playlist", "/watch_videos"}


def _youtube_entry_url(entry: Dict[str, Any]) -> str:
    webpage_url = str(entry.get("webpage_url") or "").strip()
    if webpage_url.startswith(("http://", "https://")):
        return webpage_url

    raw_url = str(entry.get("url") or "").strip()
    if raw_url.startswith(("http://", "https://")):
        return raw_url

    video_id = str(entry.get("id") or raw_url or "").strip()
    if not video_id:
        return ""

    return f"https://www.youtube.com/watch?v={video_id}"


def _extract_playlist_total(data: Dict[str, Any], fallback: int = 0) -> int:
    """Best-effort playlist size from yt-dlp metadata without expanding all videos."""
    for key in (
        "playlist_count",
        "n_entries",
        "entry_count",
        "total_entries",
        "playlist_entries",
    ):
        raw = data.get(key)
        try:
            value = int(raw)
        except Exception:
            continue
        if value > 0:
            return value

    entries = data.get("entries")
    if isinstance(entries, list) and len(entries) > fallback:
        return len(entries)

    try:
        return max(0, int(fallback or 0))
    except Exception:
        return 0


def get_youtube_playlist_items(
    url: str,
    *,
    max_items: int = 3,
    start_index: int = 1,
) -> List[Dict[str, str]]:
    """Return a small slice of a YouTube playlist without resolving streams.

    This is intentionally lazy. Large playlists should not be fully expanded or
    fully resolved up front. Call this with start_index/max_items to maintain a
    small rolling queue buffer.
    """
    if not is_youtube_playlist_url(url):
        return []

    safe_max = max(1, min(int(max_items or 3), 10))
    safe_start = max(1, int(start_index or 1))
    safe_end = safe_start + safe_max - 1

    yt_dlp_args = [
        "--no-warnings",
        "--yes-playlist",
        "--flat-playlist",
        "--playlist-start",
        str(safe_start),
        "--playlist-end",
        str(safe_end),
        "--dump-single-json",
        url,
    ]

    try:
        proc, _ = _run_yt_dlp_with_cookie_fallback(
            yt_dlp_args,
            require_output=True,
            purpose=f"playlist lookup {safe_start}-{safe_end}",
        )
    except Exception as e:
        log.warning("yt-dlp playlist lookup failed to start: %s", e)
        return []

    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0 or not stdout:
        stderr = (proc.stderr or "").strip()
        if stderr:
            log.warning("yt-dlp playlist lookup failed: %s", stderr)
        return []

    try:
        data = json.loads(stdout)
    except Exception as e:
        log.warning("Could not parse yt-dlp playlist JSON: %s", e)
        return []

    entries = data.get("entries")
    if not isinstance(entries, list):
        return []

    playlist_title = str(data.get("title") or data.get("playlist_title") or "YouTube Playlist").strip() or "YouTube Playlist"
    playlist_uploader = str(data.get("uploader") or data.get("channel") or "").strip()
    playlist_total = _extract_playlist_total(data, fallback=0)

    results: List[Dict[str, str]] = []
    seen_urls = set()

    for offset, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        if entry.get("_type") == "url" and entry.get("ie_key") not in {None, "Youtube", "YoutubeTab"}:
            continue

        actual_index = safe_start + offset
        item_url = _youtube_entry_url(entry)
        if not item_url or item_url in seen_urls:
            continue
        seen_urls.add(item_url)

        title = str(entry.get("title") or entry.get("alt_title") or "").strip()
        if not title or title.lower() in {"[private video]", "[deleted video]"}:
            title = f"Playlist Video {actual_index}"

        uploader = str(entry.get("uploader") or entry.get("channel") or playlist_uploader or "").strip()

        results.append(
            {
                "url": item_url,
                "title": title,
                "uploader": uploader,
                "playlist_title": playlist_title,
                "playlist_url": url,
                "playlist_total": str(playlist_total) if playlist_total > 0 else "",
                "index": str(actual_index),
            }
        )

    return results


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


def _find_cookies_txt_file() -> Optional[str]:
    global YTDLP_LOGGED_COOKIES_FILE

    candidates: List[Path] = []
    module_dir = Path(__file__).resolve().parent
    project_dir = module_dir.parent
    cwd = Path.cwd()

    for name in YTDLP_COOKIES_TXT_CANDIDATES:
        if not name:
            continue
        p = Path(name)
        if p.is_absolute():
            candidates.append(p)
        else:
            candidates.append(module_dir / p)
            candidates.append(cwd / "yt" / p)
            candidates.append(project_dir / "yt" / p)
            candidates.append(cwd / p)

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
            "cookies.txt was not found in the yt folder. "
            "Put a valid cookies.txt at yt/cookies.txt."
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
    attempts = [
        "best",
    ]

    last_error = "No playable URL found"

    for fmt in attempts:
        lines, err = _run_ytdlp_get_urls(
            url,
            format_selector=fmt,
            sort_selector=None,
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
        # Playlist expansion is handled by ui.py/core.py in small rolling slices.
        # resolve_stream_url() should only resolve the single video URL it is given.
        video_url, audio_url = resolve_youtube_stream_url(url)
        metadata = get_youtube_metadata(url)
        return video_url, STREAM_SOURCE_YOUTUBE, audio_url, metadata

    return url, STREAM_SOURCE_DIRECT, None, {}
