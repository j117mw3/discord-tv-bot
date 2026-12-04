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

# One yt-dlp resolve call only. Prefer exact 1080p when it exists, never pick
# video above 1080p, and fall back to the best available quality at/below 1080p.
YOUTUBE_FORMAT_SELECTOR_1080 = (
    f"bestvideo*[height={YOUTUBE_MAX_HEIGHT}]+bestaudio/"
    f"best*[vcodec!=none][acodec!=none][height={YOUTUBE_MAX_HEIGHT}]/"
    f"bestvideo*[height<={YOUTUBE_MAX_HEIGHT}]+bestaudio/"
    f"best*[vcodec!=none][acodec!=none][height<={YOUTUBE_MAX_HEIGHT}]/"
    f"best[height<={YOUTUBE_MAX_HEIGHT}]"
)
YOUTUBE_FORMAT_SORT_1080 = f"res:{YOUTUBE_MAX_HEIGHT},ext:mp4:m4a"

LAST_YTDLP_AUTH_ERROR = ""
LAST_YTDLP_COOKIE_SOURCE = ""
YTDLP_AUTH_NEEDED = False
YTDLP_COOKIES_TXT_CANDIDATES = ["cookies.txt"]
YTDLP_LOGGED_COOKIES_FILE = ""
_youtube_metadata_cache: Dict[str, Dict[str, str]] = {}

# Android VR client configuration (no cookies needed)
ANDROID_VR_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; SM-G973F) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/91.0.4472.114 Mobile Safari/537.36"
)
# Updated extractor arguments – no custom User-Agent, no --remote-components
ANDROID_VR_EXTRACTOR_ARGS = [
    "--extractor-args", "youtube:client=android_vr",
    "--extractor-args", "youtube:player_client=android_vr",
]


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


def extract_youtube_playlist_id(url: str) -> str:
    """Return the YouTube playlist/list ID from a URL or bare playlist ID."""
    value = str(url or "").strip()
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

    # Internal/tests can pass a bare playlist ID.
    if "://" not in value and "/" not in value:
        return value

    return ""


def normalize_youtube_playlist_url(url: str) -> str:
    """Normalize both playlist forms into a clean playlist?list= URL."""
    playlist_id = extract_youtube_playlist_id(url)
    if playlist_id:
        return f"https://www.youtube.com/playlist?list={playlist_id}"
    return str(url or "").strip()


def is_youtube_playlist_url(url: str) -> bool:
    """Return True for YouTube playlist links.

    Supported playlist forms:
    - https://youtube.com/playlist?list=...
    - https://www.youtube.com/watch?v=...&list=...

    Plain single video links like https://www.youtube.com/watch?v=... stay as
    single videos and do not trigger a playlist lookup.
    """
    if not is_youtube_url(url):
        return False

    try:
        parsed = urlparse(url.strip())
        path = (parsed.path or "").lower()
    except Exception:
        return False

    if path in {"/playlist", "/watch", "/watch_videos"}:
        return bool(extract_youtube_playlist_id(url))

    # youtu.be links can also carry a playlist list= query.
    return bool(extract_youtube_playlist_id(url))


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

    This is intentionally lazy. It uses one flat-playlist yt-dlp call for a
    small window only. It never resolves playable stream URLs for every playlist
    entry.
    """
    if not is_youtube_playlist_url(url):
        return []

    playlist_url = normalize_youtube_playlist_url(url)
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
        playlist_url,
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
                "playlist_url": playlist_url,
                "playlist_total": str(playlist_total) if playlist_total > 0 else "",
                "index": str(actual_index),
            }
        )

    return results


def _yt_dlp_command_base(use_android_vr: bool = False) -> List[str]:
    """Return base command list for yt-dlp with optional Android VR client."""
    base = []
    if importlib.util.find_spec("yt_dlp") is not None:
        base = [sys.executable, "-m", "yt_dlp"]
    else:
        yt_dlp_exe = shutil.which("yt-dlp")
        if not yt_dlp_exe:
            raise RuntimeError(
                "yt-dlp is not available. Install it into the same Python that runs the bot, "
                "or make sure the standalone yt-dlp executable is on PATH."
            )
        base = [yt_dlp_exe]
    # Removed --remote-components ejs:npm
    if use_android_vr:
        base.extend(ANDROID_VR_EXTRACTOR_ARGS)
        # No --user-agent – yt-dlp sets the correct one for android_vr
    return base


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

    # First attempt: Android VR without cookies
    cmd_vr = _yt_dlp_command_base(use_android_vr=True) + yt_dlp_args
    log.info("yt-dlp %s attempt 1: using Android VR client (no cookies)", purpose)
    try:
        proc_vr = subprocess.run(
            cmd_vr,
            capture_output=True,
            text=True,
            timeout=YTDLP_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{purpose} timed out on Android VR attempt") from e
    except Exception as e:
        log.warning("Android VR attempt failed to start: %s", e)
        proc_vr = None
    else:
        stdout_vr = (proc_vr.stdout or "").strip()
        stderr_vr = (proc_vr.stderr or "").strip()
        if proc_vr.returncode == 0 and (stdout_vr or not require_output):
            LAST_YTDLP_COOKIE_SOURCE = "android_vr"
            log.info("yt-dlp %s succeeded using Android VR client", purpose)
            return proc_vr, "android_vr"
        # If Android VR fails but we have cookies.txt, we'll fall back
        if stderr_vr:
            LAST_YTDLP_AUTH_ERROR = stderr_vr
            YTDLP_AUTH_NEEDED = _is_youtube_signin_error(stderr_vr)
            log.warning("Android VR failed: %s", stderr_vr)

    # Fallback: cookies.txt if available
    cookies_file = _find_cookies_txt_file()
    if cookies_file:
        cmd_cookie = (
            _yt_dlp_command_base(use_android_vr=False)
            + ["-v", "--remote-components", "ejs:github"]
            + ["--cookies", cookies_file]
            + yt_dlp_args
        )
        cookie_label = f"cookies.txt: {cookies_file}"
        log.info("yt-dlp %s attempt 2: using %s", purpose, cookie_label)
        try:
            proc_cookie = subprocess.run(
                cmd_cookie,
                capture_output=True,
                text=True,
                timeout=YTDLP_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"{purpose} timed out using {cookie_label}") from e
        except Exception as e:
            raise RuntimeError(f"{purpose} failed to start with {cookie_label}: {e}") from e
        stdout_cookie = (proc_cookie.stdout or "").strip()
        stderr_cookie = (proc_cookie.stderr or "").strip()
        if proc_cookie.returncode == 0 and (stdout_cookie or not require_output):
            LAST_YTDLP_COOKIE_SOURCE = cookies_file or "cookies.txt"
            log.info("yt-dlp %s succeeded using %s", purpose, cookie_label)
            return proc_cookie, cookies_file
        if stderr_cookie:
            LAST_YTDLP_AUTH_ERROR = stderr_cookie
            YTDLP_AUTH_NEEDED = _is_youtube_signin_error(stderr_cookie)
            log.warning("Cookies fallback failed: %s", stderr_cookie)
        raise RuntimeError(f"yt-dlp {purpose} failed using {cookie_label}")
    else:
        # No cookies available and Android VR failed
        raise RuntimeError(f"yt-dlp {purpose} failed (Android VR failed, no cookies.txt)")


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

    meta = _metadata_from_ytdlp_json(data if isinstance(data, dict) else {})
    _youtube_metadata_cache[url] = meta
    return dict(meta)


def _metadata_from_ytdlp_json(data: Dict[str, Any]) -> Dict[str, str]:
    return {
        "title": str(data.get("title") or "").strip(),
        "uploader": str(data.get("uploader") or data.get("channel") or data.get("channel_id") or "").strip(),
    }


def _format_direct_url(fmt: Any) -> str:
    if not isinstance(fmt, dict):
        return ""
    value = str(fmt.get("url") or "").strip()
    if value.startswith(("http://", "https://")):
        return value
    return ""


def _urls_from_ytdlp_json(data: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    requested_formats = data.get("requested_formats")
    if isinstance(requested_formats, list) and requested_formats:
        video_url = ""
        audio_url = ""

        for fmt in requested_formats:
            if not isinstance(fmt, dict):
                continue
            direct_url = _format_direct_url(fmt)
            if not direct_url:
                continue

            vcodec = str(fmt.get("vcodec") or "").lower()
            acodec = str(fmt.get("acodec") or "").lower()

            if not video_url and vcodec and vcodec != "none":
                video_url = direct_url
                continue

            if not audio_url and acodec and acodec != "none" and (not vcodec or vcodec == "none"):
                audio_url = direct_url

        if video_url:
            return video_url, audio_url or None

        first_url = _format_direct_url(requested_formats[0])
        if first_url:
            return first_url, None

    direct_url = _format_direct_url(data)
    if direct_url:
        return direct_url, None

    raise RuntimeError("No playable URL found in yt-dlp response")


def resolve_youtube_stream(url: str) -> Tuple[str, Optional[str], Dict[str, str]]:
    """Resolve a YouTube video in one yt-dlp request.

    This replaces the old multi-attempt ladder. yt-dlp gets one format selector:
    exact 1080p first, otherwise best available at/below 1080p. Metadata comes
    from the same JSON response, so playback does not need a second yt-dlp call.
    """
    yt_dlp_args = [
        "--no-warnings",
        "--no-playlist",
        "--dump-single-json",
        "--format",
        YOUTUBE_FORMAT_SELECTOR_1080,
        "--format-sort",
        YOUTUBE_FORMAT_SORT_1080,
        url,
    ]

    try:
        proc, _ = _run_yt_dlp_with_cookie_fallback(
            yt_dlp_args,
            require_output=True,
            purpose="single stream resolve",
        )
    except Exception as e:
        raise RuntimeError(str(e)) from e

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()

    if proc.returncode != 0 or not stdout:
        raise RuntimeError(stderr or "No playable URL found")

    try:
        data = json.loads(stdout)
    except Exception as e:
        raise RuntimeError(f"Could not parse yt-dlp stream JSON: {e}") from e

    if not isinstance(data, dict):
        raise RuntimeError("yt-dlp returned an invalid stream response")

    video_url, audio_url = _urls_from_ytdlp_json(data)
    metadata = _metadata_from_ytdlp_json(data)
    _youtube_metadata_cache[url] = metadata
    return video_url, audio_url, metadata


def _run_ytdlp_get_urls(
    url: str,
    *,
    format_selector: str,
    sort_selector: Optional[str] = None,
) -> Tuple[List[str], str]:
    """Compatibility helper. Still one subprocess call for the supplied selector."""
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
    video_url, audio_url, _metadata = resolve_youtube_stream(url)
    return video_url, audio_url


def resolve_stream_url(
    url: str,
    source_type: str = "",
    existing_metadata: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Optional[str], Dict[str, str]]:
    normalized_type = (source_type or "").strip().lower()
    if normalized_type not in {STREAM_SOURCE_DIRECT, STREAM_SOURCE_YOUTUBE}:
        normalized_type = STREAM_SOURCE_YOUTUBE if is_youtube_url(url) else STREAM_SOURCE_DIRECT

    if normalized_type == STREAM_SOURCE_YOUTUBE:
        video_url, audio_url, resolved_metadata = resolve_youtube_stream(url)
        metadata = dict(existing_metadata) if isinstance(existing_metadata, dict) else {}
        metadata.update({k: v for k, v in resolved_metadata.items() if v})
        return video_url, STREAM_SOURCE_YOUTUBE, audio_url, metadata

    return url, STREAM_SOURCE_DIRECT, None, {}