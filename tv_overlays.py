"""Playback-scoped social overlays. Provider and display failures are optional."""
from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections import OrderedDict
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qs, urlsplit

import aiohttp

from yt import features

log = logging.getLogger(__name__)
SHARE_ID = re.compile(r"/live/([0-9a-f]{32})\.m3u8")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
TEXT_LIMIT = 240
CHAT_RETENTION = 150
COMMENT_DISPLAY_MS = 4000
COMMENT_MIN_INTERVAL_MS = 8000
COMMENT_MAX_INTERVAL_MS = 25000
COMMENT_TIMESTAMP = re.compile(r"(?<![\w:])(?:\d{1,3}:[0-5]\d:[0-5]\d|\d{1,4}:[0-5]\d)(?![\w:])")


def youtube_id(url):
    try:
        parsed = urlsplit(url or "")
        if (parsed.scheme not in {"http", "https"} or parsed.username or parsed.password
                or parsed.port not in (None, 80, 443)):
            return None
        if parsed.hostname == "youtu.be":
            video = parsed.path.strip("/")
        elif parsed.hostname in {"www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com"}:
            if parsed.path == "/watch":
                values = parse_qs(parsed.query).get("v", [])
                video = values[0] if len(values) == 1 else ""
            elif parsed.path.startswith(("/shorts/", "/live/")):
                video = parsed.path.split("/")[-1]
            else:
                video = ""
        else:
            return None
        return video if VIDEO_ID.fullmatch(video) else None
    except (ValueError, TypeError):
        return None


def source_for(url, metadata, settings):
    try:
        source = urlsplit(url or "")
        if source.scheme != "https" or source.username or source.password or source.port not in (None, 443):
            return None
        if source.hostname == "gf.xevio.org" and settings.live_chat:
            match = SHARE_ID.fullmatch(source.path)
            if match:
                return ("chat", match[1])
        video = youtube_id(url) if settings.comments else None
        if not video or metadata.get("live_status") in {"is_live", "is_upcoming"}:
            return None
        duration = float(metadata["duration"])
        width, height = int(metadata.get("width") or 16), int(metadata.get("height") or 9)
        if math.isfinite(duration) and duration > 0 and width > 0 and height > 0:
            return ("comments", video, duration, width, height)
    except (ValueError, KeyError, TypeError, OverflowError):
        return None
    return None


def schedule_comments(comments, duration):
    end_ms = int(duration * 1000)
    schedule = {}
    untimed = []
    for name, text, original_text in comments:
        comment = (name, text)
        for match in COMMENT_TIMESTAMP.finditer(original_text):
            seconds = 0
            for part in match.group().split(":"):
                seconds = seconds * 60 + int(part)
            start = seconds * 1000
            if start < end_ms:
                schedule.setdefault(start, comment)
                break
        else:
            untimed.append(comment)

    display_ms = min(COMMENT_DISPLAY_MS, end_ms)
    if untimed and display_ms:
        last = end_ms - display_ms
        start = min(3000, last)
        interval = min(COMMENT_MAX_INTERVAL_MS,
                       max(COMMENT_MIN_INTERVAL_MS, (end_ms - start) // len(untimed)))
        fixed_cues = iter(sorted(schedule))
        cue = next(fixed_cues, None)
        index = 0
        while start <= last:
            # Leave each timestamp intact and move any overlapping untimed comment.
            while cue is not None and cue < start + display_ms:
                start = max(start, cue + COMMENT_DISPLAY_MS)
                cue = next(fixed_cues, None)
            if start > last:
                break
            schedule[start] = untimed[index % len(untimed)]
            index += 1
            start += interval
    return tuple(sorted(schedule.items()))


def comment_at(schedule, time_ms):
    index = bisect_right(schedule, time_ms, key=lambda item: item[0]) - 1
    if index >= 0:
        start, comment = schedule[index]
        if time_ms < start + COMMENT_DISPLAY_MS:
            return comment
    return None


def safe_text(text, limit=TEXT_LIMIT):
    if not isinstance(text, str):
        return ""
    return " ".join("".join(ch for ch in text[:limit * 4] if ch.isprintable() or ch.isspace()).split())[:limit]


class Chat:
    def __init__(self):
        self.messages = OrderedDict()
        self.seen = OrderedDict()
        self.connected = False
        self.last_slow = []
        self.last_slow_update = -1e9

    def accept(self, event, now):
        kind = event.get("type")
        message_id = safe_text(event.get("id"), 128)
        author_id = safe_text(event.get("author_id"), 128)
        if kind == "ready":
            self.connected = True
            return
        if kind == "unavailable":
            self.connected = False
            self.messages.clear()
        if kind in {"clear", "delete", "clear_user", "unavailable"}:
            self.last_slow_update = -1e9
        if kind == "clear":
            self.messages.clear()
        elif kind == "clear_user" and author_id:
            for key, (_, owner, _, _) in list(self.messages.items()):
                if owner == author_id:
                    self.messages.pop(key)
        elif kind == "delete" and message_id:
            self.messages.pop(message_id, None)
            self._remember(message_id)
        elif kind == "message" and message_id and message_id not in self.seen:
            name, text = safe_text(event.get("name"), 32), safe_text(event.get("text"))
            if text:
                self._remember(message_id)
                self.messages[message_id] = (now, author_id, name, text)
                if len(self.messages) > 2000:
                    self.messages.popitem(last=False)

    def _remember(self, message_id):
        self.seen[message_id] = None
        if len(self.seen) > 4000:
            self.seen.popitem(last=False)

    def visible(self, now, delay, side):
        while self.messages and now - next(iter(self.messages.values()))[0] > CHAT_RETENTION:
            self.messages.popitem(last=False)
        rows = [(time_received, name, text) for time_received, _, name, text in self.messages.values()
                if now - time_received >= delay]
        if side:
            return [(name, text, 1) for _, name, text in rows[-80:]]
        if now - self.last_slow_update < 1:
            return self.last_slow
        self.last_slow_update = now
        clustered = OrderedDict()
        for received, name, text in rows:
            if now - received - delay > 12:
                continue
            key = text.casefold()
            count = clustered.get(key, ("", "", 0))[2]
            clustered[key] = (name, text if len(text) <= 100 else text[:99] + "…", count + 1)
            clustered.move_to_end(key)
        self.last_slow = list(clustered.values())[-3:]
        return self.last_slow


class OverlayDisplay:
    def __init__(self):
        self.process = None
        self.last = None
        self.retry_at = 0

    async def send(self, frame):
        if self.process and self.process.returncode is not None:
            self.process = None
            self.last = None
            self.retry_at = time.monotonic() + 5
        if not self.process:
            if not frame or time.monotonic() < self.retry_at:
                return
            self.process = await asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).with_name("tv_overlay_window.py")), str(os.getpid()),
                stdin=asyncio.subprocess.PIPE,
            )
        if frame == self.last:
            return
        self.process.stdin.write((json.dumps(frame, ensure_ascii=True) + "\n").encode())
        try:
            await asyncio.wait_for(self.process.stdin.drain(), 0.5)
        except (TimeoutError, BrokenPipeError, ConnectionResetError):
            await self.close()
            self.retry_at = time.monotonic() + 5
            return
        self.last = frame

    async def close(self):
        process, self.process = self.process, None
        self.last = None
        if process and process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                process.terminate()
                await process.wait()


class Overlays:
    def __init__(self, snapshot, preferences, display=None, status=None):
        self.snapshot = snapshot
        self.status = status
        self.comment_cache = OrderedDict()
        self.preferences = preferences
        self.display = display or OverlayDisplay()
        endpoint = os.getenv("GOONFLIX_OVERLAY_URL", "https://gf.xevio.org").rstrip("/")
        try:
            parsed = urlsplit(endpoint)
            allowed = parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname == "127.0.0.1")
            self.endpoint = endpoint if allowed and parsed.hostname and not (
                parsed.username or parsed.password or parsed.query or parsed.fragment
            ) else ""
        except ValueError:
            self.endpoint = ""
        self.token = os.getenv("GOONFLIX_OVERLAY_TOKEN", "")
        self.chat = Chat()
        self.comments = []

    async def run(self):
        if not sys.platform.startswith("linux") or not os.getenv("DISPLAY"):
            return
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        feed = None
        current = None
        async with aiohttp.ClientSession(headers=headers) as session:
            try:
                while True:
                    settings = self.preferences()
                    sample = None
                    if settings.comments or settings.live_chat:
                        try:
                            sample = await asyncio.to_thread(self.snapshot, settings)
                        except (OSError, RuntimeError, ValueError):
                            log.debug("Could not read the active video for overlays", exc_info=True)
                    key, playback_ms = sample or (None, 0)
                    if key != current:
                        if feed:
                            feed.cancel()
                            await asyncio.gather(feed, return_exceptions=True)
                        self.chat = Chat()
                        self.comments = []
                        current = key
                        feed = asyncio.create_task(self._receive(session, key[1], key[0])) if key else None
                    frame = {}
                    if key:
                        source = key[1]
                        if source[0] == "comments":
                            comment = comment_at(self.comments, playback_ms)
                            if comment:
                                frame = {"comment": comment, "aspect": source[3] / source[4], "playback": key[0]}
                        else:
                            side = settings.chat_layout == "side"
                            chat = self.chat.visible(time.monotonic(), settings.chat_delay, side)
                            if chat or (side and self.chat.connected):
                                frame = {"chat": chat, "side": side, "playback": key[0]}
                    try:
                        if settings.comments or settings.live_chat:
                            await self.display.send(frame)
                        else:
                            await self.display.close()
                    except (OSError, RuntimeError):
                        log.warning("Could not show the desktop overlay", exc_info=True)
                        await self.display.close()
                        self.display.retry_at = time.monotonic() + 10
                    await asyncio.sleep(0.2 if sample else 0.5)
            finally:
                if feed:
                    feed.cancel()
                    await asyncio.gather(feed, return_exceptions=True)
                await self.display.close()

    async def _receive(self, session, source, playback_token):
        if source[0] == "comments":
            await self._receive_comments(session, source[1], source[2], playback_token)
        elif self.endpoint:
            await self._receive_chat(session, source[1])

    async def _receive_comments(self, session, video, duration, playback_token=None):
        async def report(message):
            if self.status is not None:
                await self.status("Comments", playback_token, message)

        await report("Loading")
        cached = self.comment_cache.get(video)
        if cached and time.monotonic() < cached[0]:
            self.comments = schedule_comments(cached[1], duration)
        else:
            try:
                try:
                    records = await self._server_comments(session, video) if self.endpoint else None
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, TypeError, AttributeError):
                    records = None
                if records is None:
                    records = await features.comments(video)
                sanitized = []
                for record in records[:30]:
                    if isinstance(record, dict):
                        original = safe_text(record.get("text"), 1000)
                        if original:
                            sanitized.append((safe_text(record.get("name"), 32), original[:170], original))
                self.comments = schedule_comments(sanitized, duration)
                self.comment_cache[video] = (time.monotonic() + 300, sanitized)
                self.comment_cache.move_to_end(video)
                if len(self.comment_cache) > 128:
                    self.comment_cache.popitem(last=False)
            except (OSError, RuntimeError, asyncio.TimeoutError, ValueError, TypeError, AttributeError):
                log.info("YouTube comments fetch failed")
                await report("Could not load")
                return
        await report("Ready" if self.comments else "No comments available")

    async def _server_comments(self, session, video):
        async with session.get(f"{self.endpoint}/overlays/youtube/{video}/comments",
                               timeout=aiohttp.ClientTimeout(total=5), allow_redirects=False) as response:
            if response.status != 200:
                return None
            body = await read_limited(response.content, 64 * 1024)
            records = json.loads(body).get("comments")
            return records if isinstance(records, list) else None

    async def _receive_chat(self, session, share):
        retry = 1
        while True:
            try:
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=35)
                async with session.get(f"{self.endpoint}/overlays/chat/{share}/events",
                                       timeout=timeout, allow_redirects=False) as response:
                    if response.status in {401, 403, 404, 410}:
                        return
                    if response.status == 200:
                        retry = 1
                        async for line in response.content:
                            if line.startswith(b"data: ") and len(line) <= 4096:
                                try:
                                    event = json.loads(line[6:])
                                    if isinstance(event, dict):
                                        self.chat.accept(event, time.monotonic())
                                except ValueError:
                                    continue
            except (aiohttp.ClientError, OSError, ValueError, TimeoutError):
                log.debug("Chat overlay disconnected")
            self.chat.accept({"type": "unavailable"}, time.monotonic())
            await asyncio.sleep(retry)
            retry = min(30, retry * 2)


async def read_limited(stream, maximum):
    body = bytearray()
    async for block in stream.iter_chunked(4096):
        body.extend(block)
        if len(body) > maximum:
            raise ValueError("Overlay response too large")
    return body
