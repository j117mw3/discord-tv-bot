"""Optional, cancellable YouTube requests for the active video."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import subprocess
import tempfile

from . import yt

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
CAPTION_LIMIT = 4 * 1024 * 1024
LANGUAGES = ("en", "en-orig", "en-US", "en-GB")


def _url(video: str) -> str:
    if not VIDEO_ID.fullmatch(video):
        raise ValueError("Invalid YouTube ID")
    return f"https://www.youtube.com/watch?v={video}"


async def _extract(video, switches):
    base = await asyncio.to_thread(yt._yt_dlp_command_base)
    cmd = base + ["--ignore-config", "--no-playlist", "--skip-download", "--no-progress",
                  "--socket-timeout", "7", "--retries", "1", "--extractor-retries", "1"]
    for cookies in (False, True):
        auth = []
        if cookies:
            path = await asyncio.to_thread(yt._find_cookies_txt_file)
            if not path:
                break
            auth = ["--cookies", path]
        proc = await asyncio.create_subprocess_exec(
            *(cmd + auth + switches + ["--", _url(video)]),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), 24)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()
            raise
        if proc.returncode == 0:
            return stdout
        if cookies or not yt.is_youtube_auth_error(stderr.decode("utf-8", "replace")):
            break
    raise OSError("YouTube extraction failed")


async def captions(video):
    failed = False
    with tempfile.TemporaryDirectory(prefix="goonflix-caption-fetch-") as directory:
        for flag in ("--write-subs", "--write-auto-subs"):
            try:
                await _extract(video, [
                    "--no-simulate", flag, "--sub-langs", ",".join(LANGUAGES), "--sub-format", "vtt",
                    "--output", str(Path(directory) / "caption.%(ext)s"),
                ])
            except (OSError, asyncio.TimeoutError):
                failed = True
                for artifact in Path(directory).glob("caption.*.vtt"):
                    artifact.unlink(missing_ok=True)
                continue
            for language in LANGUAGES:
                path = Path(directory) / f"caption.{language}.vtt"
                if path.is_file() and 0 < path.stat().st_size <= CAPTION_LIMIT:
                    content = path.read_bytes()
                    if content.lstrip(b"\xef\xbb\xbf").startswith(b"WEBVTT") and b"-->" in content:
                        return content
                    failed = True
    if failed:
        raise OSError("YouTube captions could not be retrieved")
    return None


async def comments(video):
    output = await _extract(video, [
        "--get-comments", "--extractor-args",
        "youtube:comment_sort=top;max_comments=30,30,0,0,1", "--dump-single-json",
    ])
    data = json.loads(output)
    records = data.get("comments")
    if records is None and data.get("comment_count") == 0:
        return []
    if not isinstance(records, list):
        raise ValueError("YouTube did not return a comments list")
    result = []
    for record in records[:30]:
        if not isinstance(record, dict) or record.get("parent") not in (None, "root"):
            continue
        if isinstance(record.get("text"), str) and record["text"].strip():
            result.append({"name": record.get("author"), "text": record["text"]})
    return result
