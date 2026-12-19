"""Goonflix whole-show protocol and per-submission progress."""
import asyncio
from dataclasses import dataclass, field
import json
import os
import re
import unicodedata
from urllib.parse import urlsplit

import aiohttp

from browser_requests import gf2_http_url

BASE = os.getenv("GOONFLIX_GF3_BASE_URL", "").strip().rstrip("/")
REQUEST_TIMEOUT = 50
RESTORE_ATTEMPTS = 120
TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,512}")


def submission(content):
    if not isinstance(content, str) or len(content) > 2000:
        return None
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or type(data.get("v")) is not int or data["v"] != 1:
        return None
    return identity(data.get("token"), data.get("title"))


def identity(token, title):
    if not isinstance(token, str) or token in {".", ".."} or not TOKEN.fullmatch(token):
        return None
    # Queue and panel templates also render this value outside code spans.
    # Neutralize Discord formatting, URL delimiters and mentions once at intake.
    title = title if isinstance(title, str) else ""
    title = "".join(c for c in title if not unicodedata.category(c).startswith("C"))
    syntax = "*_~`|[]()<>@:/\\.#>-"
    table = {ord(c): ord(c) + 0xFEE0 for c in syntax}
    return token, title.strip()[:180].translate(table) or "Goonflix show"


class ShowError(Exception):
    pass


class StaleProgress(ShowError):
    pass


async def request(token, action, *, after=None, failed=None, progress=None):
    if not TOKEN.fullmatch(token):
        raise ShowError("Invalid show token")
    if not BASE or gf2_http_url(BASE) != BASE:
        raise ShowError("Set GOONFLIX_GF3_BASE_URL before using Stremio")
    base = urlsplit(BASE)
    if base.scheme != "https" or base.query or base.fragment:
        raise ShowError("GOONFLIX_GF3_BASE_URL must be an HTTPS base without a query or fragment")
    url = f"{BASE}/{token}/{action}"
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as client:
        for attempt in range(2):
            try:
                async with client.request(
                    "GET" if progress is None else "POST", url,
                    params={"after": after} if after else {"failed": failed} if failed else None, json=progress,
                    allow_redirects=False,
                ) as response:
                    if response.status in {408, 429} or response.status >= 500:
                        if attempt == 0:
                            await asyncio.sleep(3)
                            continue
                    if response.status == 409 and progress is not None:
                        raise StaleProgress()
                    if response.status == 204 or (progress is not None and response.status == 200):
                        return None
                    if response.status != 200:
                        raise ShowError(f"{action} returned HTTP {response.status}")
                    data = await response.json()
                    if not isinstance(data, dict) or any(
                        type(data.get(key)) is not int or data[key] < 0
                        for key in ("season", "episode", "position_ms")
                    ) or data["episode"] == 0:
                        raise ShowError("Invalid episode response")
                    stream = data.get("url")
                    if not isinstance(stream, str) or gf2_http_url(stream) != stream:
                        raise ShowError("Invalid Stremio stream URL")
                    return data
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError):
                if attempt:
                    raise ShowError(f"{action} connection failed after retry") from None
                await asyncio.sleep(1)
            except (ValueError, aiohttp.ContentTypeError):
                raise ShowError("Invalid episode response") from None


@dataclass
class Session:
    token: str
    title: str
    episode: dict | None = None
    sequence: int = 0
    stale: bool = False
    failed_urls: set = field(default_factory=set)
    confirmed_sequence: int = 0
    confirmed: str = "no confirmed save"
    ready: bool = False
    playback: int | None = None

    def progress(self, position):
        self.sequence += 1
        return {"season": self.episode["season"], "episode": self.episode["episode"],
                "position_ms": position, "sequence": self.sequence}
