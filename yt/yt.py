from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("tv_bot")

STREAM_SOURCE_DIRECT = "direct"
STREAM_SOURCE_YOUTUBE = "youtube"
def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(str(os.getenv(name, default)).strip())
    except Exception:
        value = default
    return max(minimum, min(maximum, value))


YTDLP_TIMEOUT_SECONDS = _env_int("TV_YTDLP_TIMEOUT_SECONDS", 45, 10, 300)
YTDLP_MAX_CONCURRENT = _env_int("TV_YTDLP_MAX_CONCURRENT", 1, 1, 6)
YTDLP_QUEUE_WAIT_SECONDS = _env_int("TV_YTDLP_QUEUE_WAIT_SECONDS", 90, 5, 600)
YTDLP_ERROR_TEXT_LIMIT = _env_int("TV_YTDLP_ERROR_TEXT_LIMIT", 3000, 500, 20000)
YOUTUBE_METADATA_CACHE_MAX = _env_int("TV_YOUTUBE_METADATA_CACHE_MAX", 256, 16, 4096)
YOUTUBE_METADATA_CACHE_TTL_SECONDS = _env_int(
    "TV_YOUTUBE_METADATA_CACHE_TTL_SECONDS",
    6 * 60 * 60,
    60,
    7 * 24 * 60 * 60,
)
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

# A small process gate protects the host from bursts of simultaneous yt-dlp
# calls while still allowing normal playback plus one metadata/playlist lookup.
_YTDLP_REQUEST_SEMAPHORE = threading.BoundedSemaphore(YTDLP_MAX_CONCURRENT)
_YTDLP_STATUS_LOCK = threading.RLock()
_YTDLP_ACTIVE_REQUESTS = 0
_YTDLP_VERSION_LOGGED = False

# Bounded TTL/LRU metadata cache. A year of unique YouTube links must not grow
# this dictionary forever. Cache values are (saved_monotonic, metadata).
_YOUTUBE_METADATA_CACHE_LOCK = threading.RLock()
_youtube_metadata_cache: "OrderedDict[str, Tuple[float, Dict[str, str]]]" = OrderedDict()

# Android VR client configuration (no cookies needed).
ANDROID_VR_EXTRACTOR_ARGS = [
    "--extractor-args", "youtube:client=android_vr",
    "--extractor-args", "youtube:player_client=android_vr",
]



def _short_error(value: Any, limit: int = YTDLP_ERROR_TEXT_LIMIT) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    # Keep logs readable and prevent verbose extractor diagnostics from becoming
    # an unbounded Discord-bot log entry.
    text = "\n".join(line.rstrip() for line in text.splitlines() if line.strip())
    if len(text) <= limit:
        return text
    head = max(1, int(limit * 0.7))
    tail = max(1, limit - head - 32)
    return f"{text[:head]}\n... [truncated] ...\n{text[-tail:]}"


def _metadata_cache_key(url: str) -> str:
    return str(url or "").strip()


def _metadata_cache_get(url: str) -> Optional[Dict[str, str]]:
    key = _metadata_cache_key(url)
    if not key:
        return None

    now = time.monotonic()
    with _YOUTUBE_METADATA_CACHE_LOCK:
        cached = _youtube_metadata_cache.get(key)
        if cached is None:
            return None

        saved_at, metadata = cached
        if now - saved_at > YOUTUBE_METADATA_CACHE_TTL_SECONDS:
            _youtube_metadata_cache.pop(key, None)
            return None

        _youtube_metadata_cache.move_to_end(key)
        return dict(metadata)


def _metadata_cache_put(url: str, metadata: Dict[str, str]) -> None:
    key = _metadata_cache_key(url)
    if not key or not isinstance(metadata, dict):
        return

    clean = {
        str(name): str(value)
        for name, value in metadata.items()
        if str(value or "").strip()
    }
    if not clean:
        return

    with _YOUTUBE_METADATA_CACHE_LOCK:
        _youtube_metadata_cache[key] = (time.monotonic(), clean)
        _youtube_metadata_cache.move_to_end(key)
        while len(_youtube_metadata_cache) > YOUTUBE_METADATA_CACHE_MAX:
            _youtube_metadata_cache.popitem(last=False)


def clear_youtube_metadata_cache() -> None:
    with _YOUTUBE_METADATA_CACHE_LOCK:
        _youtube_metadata_cache.clear()


def get_ytdlp_version() -> str:
    if importlib.util.find_spec("yt_dlp") is not None:
        try:
            return importlib.metadata.version("yt-dlp")
        except Exception:
            return "python-module"

    executable = shutil.which("yt-dlp")
    return str(executable or "unavailable")


def _set_auth_status(*, error: str = "", cookie_source: str = "", auth_needed: bool = False) -> None:
    global LAST_YTDLP_AUTH_ERROR, LAST_YTDLP_COOKIE_SOURCE, YTDLP_AUTH_NEEDED
    with _YTDLP_STATUS_LOCK:
        LAST_YTDLP_AUTH_ERROR = _short_error(error)
        LAST_YTDLP_COOKIE_SOURCE = str(cookie_source or "")
        YTDLP_AUTH_NEEDED = bool(auth_needed)


def _enter_ytdlp_request(purpose: str) -> None:
    global _YTDLP_ACTIVE_REQUESTS
    acquired = _YTDLP_REQUEST_SEMAPHORE.acquire(timeout=YTDLP_QUEUE_WAIT_SECONDS)
    if not acquired:
        raise RuntimeError(
            f"yt-dlp {purpose} waited more than {YTDLP_QUEUE_WAIT_SECONDS}s for an available slot"
        )
    with _YTDLP_STATUS_LOCK:
        _YTDLP_ACTIVE_REQUESTS += 1


def _leave_ytdlp_request() -> None:
    global _YTDLP_ACTIVE_REQUESTS
    with _YTDLP_STATUS_LOCK:
        _YTDLP_ACTIVE_REQUESTS = max(0, _YTDLP_ACTIVE_REQUESTS - 1)
    _YTDLP_REQUEST_SEMAPHORE.release()


def _run_ytdlp_process(cmd: List[str], *, purpose: str, method_label: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=YTDLP_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"{purpose} timed out after {YTDLP_TIMEOUT_SECONDS}s using {method_label}"
        ) from exc
    except Exception as exc:
        raise RuntimeError(f"{purpose} failed to start using {method_label}: {exc}") from exc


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
    try:
        safe_max = max(1, min(int(max_items or 3), 10))
    except Exception:
        safe_max = 3
    try:
        safe_start = max(1, int(start_index or 1))
    except Exception:
        safe_start = 1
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
    """Return the yt-dlp command, using the bot's current Python when possible."""
    global _YTDLP_VERSION_LOGGED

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

    with _YTDLP_STATUS_LOCK:
        if not _YTDLP_VERSION_LOGGED:
            log.info("yt-dlp runtime: %s", get_ytdlp_version())
            _YTDLP_VERSION_LOGGED = True

    if use_android_vr:
        base.extend(ANDROID_VR_EXTRACTOR_ARGS)
    return base


def _is_youtube_signin_error(stderr: str) -> bool:
    value = (stderr or "").lower()
    return "sign in to confirm you're not a bot" in value or "use --cookies-from-browser or --cookies" in value



def get_ytdlp_auth_status() -> Dict[str, str]:
    with _YTDLP_STATUS_LOCK:
        return {
            "needed": "yes" if YTDLP_AUTH_NEEDED else "no",
            "last_error": LAST_YTDLP_AUTH_ERROR,
            "last_cookie_source": LAST_YTDLP_COOKIE_SOURCE,
        }



def get_ytdlp_runtime_status() -> Dict[str, Any]:
    with _YTDLP_STATUS_LOCK:
        active = _YTDLP_ACTIVE_REQUESTS
    with _YOUTUBE_METADATA_CACHE_LOCK:
        cache_entries = len(_youtube_metadata_cache)
    return {
        "version": get_ytdlp_version(),
        "active_requests": active,
        "max_concurrent": YTDLP_MAX_CONCURRENT,
        "metadata_cache_entries": cache_entries,
        "metadata_cache_max": YOUTUBE_METADATA_CACHE_MAX,
        "metadata_cache_ttl_seconds": YOUTUBE_METADATA_CACHE_TTL_SECONDS,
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
    """Run Android VR first, then cookies.txt for every kind of first-attempt failure.

    In particular, a timeout is a failed attempt—not a reason to skip the cookie
    fallback. The semaphore covers the complete two-attempt sequence so bursts of
    requests cannot spawn an unlimited number of extractor processes.
    """
    _enter_ytdlp_request(purpose)
    try:
        _set_auth_status()
        failures: List[str] = []

        cmd_vr = _yt_dlp_command_base(use_android_vr=True) + list(yt_dlp_args)
        log.info("yt-dlp %s attempt 1: Android VR client (no cookies)", purpose)
        try:
            proc_vr = _run_ytdlp_process(
                cmd_vr,
                purpose=purpose,
                method_label="Android VR",
            )
        except RuntimeError as exc:
            failure = str(exc)
            failures.append(failure)
            _set_auth_status(error=failure)
            log.warning("yt-dlp %s Android VR attempt failed: %s", purpose, _short_error(failure, 1200))
        else:
            stdout_vr = (proc_vr.stdout or "").strip()
            stderr_vr = (proc_vr.stderr or "").strip()
            if proc_vr.returncode == 0 and (stdout_vr or not require_output):
                _set_auth_status(cookie_source="android_vr")
                log.info("yt-dlp %s succeeded using Android VR", purpose)
                return proc_vr, "android_vr"

            failure = stderr_vr or (
                f"Android VR exited with code {proc_vr.returncode}"
                if proc_vr.returncode
                else "Android VR returned no output"
            )
            failures.append(failure)
            _set_auth_status(
                error=failure,
                auth_needed=_is_youtube_signin_error(failure),
            )
            log.warning("yt-dlp %s Android VR attempt failed: %s", purpose, _short_error(failure, 1200))

        cookies_file = _find_cookies_txt_file()
        if not cookies_file:
            details = _short_error(" | ".join(failures), 1800)
            raise RuntimeError(
                f"yt-dlp {purpose} failed using Android VR and no cookies.txt was found"
                + (f": {details}" if details else "")
            )

        # Keep remote-components because current YouTube extraction may need the
        # external EJS component, but avoid -v because verbose stderr can be huge.
        cmd_cookie = (
            _yt_dlp_command_base(use_android_vr=False)
            + ["--remote-components", "ejs:github", "--cookies", cookies_file]
            + list(yt_dlp_args)
        )
        cookie_label = f"cookies.txt: {cookies_file}"
        log.info("yt-dlp %s attempt 2: using %s", purpose, cookie_label)

        try:
            proc_cookie = _run_ytdlp_process(
                cmd_cookie,
                purpose=purpose,
                method_label=cookie_label,
            )
        except RuntimeError as exc:
            failure = str(exc)
            failures.append(failure)
            _set_auth_status(error=failure, cookie_source=cookies_file)
            raise RuntimeError(_short_error(" | ".join(failures), 2400)) from exc

        stdout_cookie = (proc_cookie.stdout or "").strip()
        stderr_cookie = (proc_cookie.stderr or "").strip()
        if proc_cookie.returncode == 0 and (stdout_cookie or not require_output):
            _set_auth_status(cookie_source=cookies_file)
            log.info("yt-dlp %s succeeded using %s", purpose, cookie_label)
            return proc_cookie, cookies_file

        failure = stderr_cookie or (
            f"cookies fallback exited with code {proc_cookie.returncode}"
            if proc_cookie.returncode
            else "cookies fallback returned no output"
        )
        failures.append(failure)
        _set_auth_status(
            error=failure,
            cookie_source=cookies_file,
            auth_needed=_is_youtube_signin_error(failure),
        )
        log.warning("yt-dlp %s cookies fallback failed: %s", purpose, _short_error(failure, 1200))
        raise RuntimeError(
            f"yt-dlp {purpose} failed after Android VR and cookies.txt attempts: "
            f"{_short_error(' | '.join(failures), 2400)}"
        )
    finally:
        _leave_ytdlp_request()



def get_youtube_metadata(url: str) -> Dict[str, str]:
    cached = _metadata_cache_get(url)
    if cached is not None:
        return cached

    yt_dlp_args = [
        "--no-warnings",
        "--no-playlist",
        "--dump-single-json",
        str(url or "").strip(),
    ]

    try:
        proc, _ = _run_yt_dlp_with_cookie_fallback(
            yt_dlp_args,
            require_output=True,
            purpose="metadata lookup",
        )
    except Exception as exc:
        log.warning("yt-dlp metadata lookup failed: %s", _short_error(exc, 1200))
        return {}

    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0 or not stdout:
        stderr = (proc.stderr or "").strip()
        if stderr:
            log.warning("yt-dlp metadata lookup failed: %s", _short_error(stderr, 1200))
        return {}

    try:
        data = json.loads(stdout)
    except Exception as exc:
        log.warning("Could not parse yt-dlp metadata JSON: %s", exc)
        return {}

    metadata = _metadata_from_ytdlp_json(data if isinstance(data, dict) else {})
    _metadata_cache_put(url, metadata)
    return dict(metadata)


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
    _metadata_cache_put(url, metadata)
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