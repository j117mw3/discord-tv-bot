"""Goonflix whole-show protocol and per-submission progress."""
import asyncio
from dataclasses import dataclass, field
import time
import json
import re
from urllib.parse import urlsplit

import aiohttp

from browser_requests import gf2_http_url

BASE = "https://gf.xevio.org/show"
REQUEST_TIMEOUT = 30
RESTORE_ATTEMPTS = 120
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")


def submission(content):
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return identity(data.get("token"), data.get("title"))


def identity(token, title):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        return None
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200:
        return None
    return token, title.strip()


class ShowError(Exception):
    pass


async def request(token, action, *, after=None, progress=None):
    if not TOKEN.fullmatch(token):
        raise ShowError("Invalid show token")
    url = f"{BASE}/{token}/{action}"
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as client:
        for attempt in range(2):
            try:
                async with client.request(
                    "GET" if progress is None else "POST", url,
                    params={"after": after} if after else None, json=progress,
                    allow_redirects=False,
                ) as response:
                    if response.status in {408, 429} or response.status >= 500:
                        if attempt == 0:
                            await asyncio.sleep(1)
                            continue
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
                    if not isinstance(stream, str) or gf2_http_url(stream) != stream or urlsplit(stream).netloc != "stremio.xevio.org" or urlsplit(stream).scheme != "https":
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
    sequence: int = field(default_factory=lambda: time.time_ns() // 1000)
    confirmed_sequence: int = 0
    confirmed: str = "no confirmed save"
    ready: bool = False
    playback: int | None = None

    def progress(self, position):
        self.sequence += 1
        return {"season": self.episode["season"], "episode": self.episode["episode"],
                "position_ms": position, "sequence": self.sequence}
