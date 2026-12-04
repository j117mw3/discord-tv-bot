from __future__ import annotations

import os
import re
import time
from collections import OrderedDict, deque
from urllib.parse import parse_qs, urlsplit

_REQUEST = re.compile(r"GF1_([A-Za-z0-9_-]{11})_([0-9a-f]{32})")
_DEFAULT_WEBHOOK_ID = ""
_MAX_AGE = 120
_GF2_DUPLICATE_SECONDS = 600
_GF2_REQUEST = re.compile(r"GF2_([0-9a-f]{32})")
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


def gf2_http_url(content: str) -> str | None:
    url = content.strip()
    if not url or len(url) > 2000 or any(
        c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "<>\\" for c in url
    ):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in {None, 80, 443}):
            return None
    except ValueError:
        return None
    return url


def canonical_youtube_share(content: str) -> str | None:
    url = gf2_http_url(content)
    if url is None:
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.port is not None):
            return None
        if parsed.hostname == "youtu.be":
            video_id = parsed.path.strip("/")
        elif parsed.hostname in _YOUTUBE_HOSTS:
            if parsed.path == "/watch":
                ids = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
                video_id = ids[0] if len(ids) == 1 else ""
            else:
                parts = parsed.path.strip("/").split("/")
                video_id = parts[1] if len(parts) == 2 and parts[0] in {"shorts", "live"} else ""
        else:
            return None
    except ValueError:
        return None
    if not _VIDEO_ID.fullmatch(video_id):
        return None
    return f"https://www.youtube.com/watch?v={video_id}"



class BrowserRequests:
    def __init__(self, webhook_ids: set[int]) -> None:
        self.webhook_ids = webhook_ids
        self.recent: OrderedDict[tuple[int, str], float] = OrderedDict()
        self.gf2_recent: OrderedDict[tuple[int, str], float] = OrderedDict()
        self.bursts: dict[int, deque[float]] = {webhook_id: deque() for webhook_id in webhook_ids}

    @classmethod
    def from_environment(cls) -> BrowserRequests:
        return cls({
            int(value.strip())
            for value in os.getenv("GOONFLIX_WEBHOOK_IDS", _DEFAULT_WEBHOOK_ID).split(",")
            if value.strip()
        })

    def match(self, webhook_id: int | None, username: str) -> tuple[str, str] | None:
        if webhook_id not in self.webhook_ids:
            return None
        match = _REQUEST.fullmatch(username)
        if match:
            video_id, request_id = match.groups()
            return request_id, f"https://www.youtube.com/watch?v={video_id}"
        return None

    def match_gf2_id(self, webhook_id: int | None, username: str) -> str | None:
        if webhook_id not in self.webhook_ids:
            return None
        match = _GF2_REQUEST.fullmatch(username)
        return match.group(1) if match else None

    def match_gf3_id(self, webhook_id: int | None, username: str) -> str | None:
        if webhook_id in self.webhook_ids and re.fullmatch(r"GF3_[0-9a-f]{32}", username):
            return username[4:]
        return None

    def accept(self, webhook_id: int, request_id: str, age: float, *, gf2: bool = False) -> bool:
        if not -10 <= age <= _MAX_AGE:
            return False
        key = webhook_id, request_id
        now = time.monotonic()
        recent = self.gf2_recent if gf2 else self.recent
        duplicate_seconds = _GF2_DUPLICATE_SECONDS if gf2 else _MAX_AGE
        while recent and now - next(iter(recent.values())) > duplicate_seconds:
            recent.popitem(last=False)
        burst = self.bursts[webhook_id]
        while burst and now - burst[0] >= 10:
            burst.popleft()
        if key in recent or len(burst) >= 8:
            return False

        burst.append(now)
        recent[key] = now
        if len(recent) > 2048:
            recent.popitem(last=False)
        return True
