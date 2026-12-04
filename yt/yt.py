from __future__ import annotations

import importlib.util
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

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
        video_url, audio_url = resolve_youtube_stream_url(url)
        metadata = get_youtube_metadata(url)
        return video_url, STREAM_SOURCE_YOUTUBE, audio_url, metadata

    return url, STREAM_SOURCE_DIRECT, None, {}
