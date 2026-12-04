"""Loopback companion for the Goonflix share server."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import hmac
import json
import logging
import os
import re
import sqlite3
import time
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

log = logging.getLogger(__name__)
SHARE_ID = re.compile(r"[0-9a-f]{32}")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
LOGIN = re.compile(r"[a-z0-9_]{1,25}", re.I)
CHAT_EVENTS = {
    "channel.chat.message", "channel.chat.message_delete",
    "channel.chat.clear", "channel.chat.clear_user_messages",
}
HELIX = "https://api.twitch.tv/helix"
TWITCH_SOCKET = "wss://eventsub.wss.twitch.tv/ws"


def twitch_login(url):
    try:
        source = urlsplit(url)
        if (source.scheme != "https" or source.hostname not in {"www.twitch.tv", "twitch.tv"}
                or source.username or source.password or source.port not in (None, 443)):
            return None
        login = source.path.strip("/")
        return login.lower() if LOGIN.fullmatch(login) else None
    except (TypeError, ValueError):
        return None


def text(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def notification(payload):
    event = payload.get("event", {})
    kind = payload.get("subscription", {}).get("type")
    if kind == "channel.chat.message":
        return {
            "type": "message", "id": event["message_id"], "author_id": event["chatter_user_id"],
            "name": text(event.get("chatter_user_name"), 32), "text": text(event.get("message", {}).get("text"), 240),
        }
    if kind == "channel.chat.message_delete":
        return {"type": "delete", "id": event["message_id"]}
    if kind == "channel.chat.clear_user_messages":
        return {"type": "clear_user", "author_id": event["target_user_id"]}
    if kind == "channel.chat.clear":
        return {"type": "clear"}
    return None


@dataclass
class Channel:
    subscribers: set = field(default_factory=set)
    task: asyncio.Task | None = None
    ready: bool = False

    def publish(self, event):
        for subscriber in self.subscribers:
            if subscriber.full():
                # A stalled client must resync instead of missing moderation events.
                while not subscriber.empty():
                    subscriber.get_nowait()
                subscriber.put_nowait({"type": "clear"})
            subscriber.put_nowait(event)


class OverlayService:
    def __init__(self, db_file, admin_token, read_token="", youtube_key="", twitch_id="",
                 twitch_token="", twitch_refresh="", twitch_secret=""):
        if not admin_token or not read_token:
            raise ValueError("Both overlay admin and read tokens must be configured")
        self.admin_token = admin_token
        self.read_token = read_token
        self.youtube_key = youtube_key
        self.twitch_id = twitch_id
        self.twitch_token = twitch_token
        self.twitch_refresh = twitch_refresh
        self.twitch_secret = twitch_secret
        self.db = sqlite3.connect(db_file)
        self.db.execute("CREATE TABLE IF NOT EXISTS shares (id TEXT PRIMARY KEY, login TEXT, expires INTEGER)")
        self.db.commit()
        self.cache = OrderedDict()
        self.pending_comments = {}
        self.channels = {}
        self.refresh_lock = asyncio.Lock()
        self.session = None

    async def lifecycle(self, app):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as self.session:
            try:
                yield
            finally:
                tasks = [ch.task for ch in self.channels.values() if ch.task]
                tasks += list(self.pending_comments.values())
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                self.db.close()

    @staticmethod
    def require(request, token):
        if token and not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()
        ):
            raise web.HTTPUnauthorized()

    async def register(self, request):
        self.require(request, self.admin_token)
        share = request.match_info["share"]
        if not SHARE_ID.fullmatch(share):
            raise web.HTTPBadRequest()
        try:
            data = await request.json()
            login = twitch_login(data["url"])
            expires = data.get("expires_at", int(time.time() + 12 * 3600))
            if not login or type(expires) is not int or not time.time() < expires <= time.time() + 2 * 86400:
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise web.HTTPBadRequest(text="Expected a Twitch channel URL and a valid expiration.")
        with self.db:
            self.db.execute("DELETE FROM shares WHERE expires <= ?", (int(time.time()),))
            self.db.execute("INSERT OR REPLACE INTO shares VALUES (?, ?, ?)", (share, login, expires))
        return web.Response(status=204)

    async def comments(self, request):
        self.require(request, self.read_token)
        video = request.match_info["video"]
        if not VIDEO_ID.fullmatch(video):
            raise web.HTTPNotFound()
        if not self.youtube_key:
            raise web.HTTPServiceUnavailable()
        cached = self.cache.get(video)
        if cached and cached[0] > time.monotonic():
            return web.json_response({"comments": cached[1]})
        task = self.pending_comments.get(video)
        if task is None:
            if len(self.pending_comments) >= 8:
                raise web.HTTPTooManyRequests()
            task = self.pending_comments[video] = asyncio.create_task(self.fetch_comments(video))
            task.add_done_callback(lambda done: self.comments_done(video, done))
        try:
            comments = await asyncio.shield(task)
        except (aiohttp.ClientError, OSError, ValueError, TimeoutError):
            raise web.HTTPServiceUnavailable() from None
        return web.json_response({"comments": comments})

    def comments_done(self, video, task):
        self.pending_comments.pop(video, None)
        if not task.cancelled() and task.exception() is None:
            self.cache[video] = (time.monotonic() + 600, task.result())
            self.cache.move_to_end(video)
            if len(self.cache) > 512:
                self.cache.popitem(last=False)

    async def fetch_comments(self, video):
        async with self.session.get("https://www.googleapis.com/youtube/v3/commentThreads", params={
            "key": self.youtube_key, "part": "snippet", "videoId": video,
            "maxResults": "50", "order": "relevance", "textFormat": "plainText",
        }) as response:
            payload = await response.json()
            if response.status in {403, 404} and any(
                item.get("reason") in {"commentsDisabled", "videoNotFound"}
                for item in payload.get("error", {}).get("errors", [])
            ):
                return []
            if response.status != 200:
                # Avoid exception URLs containing the API key.
                raise OSError("YouTube comments request failed")
        records = []
        for item in payload.get("items", []):
            comment = item.get("snippet", {}).get("topLevelComment", {}).get("snippet", {})
            message = text(comment.get("textDisplay"), 170)
            if message:
                records.append({
                    "text": message, "name": text(comment.get("authorDisplayName"), 32),
                    "likes": comment.get("likeCount", 0),
                })
        records.sort(key=lambda item: item["likes"], reverse=True)
        return records[:10]

    async def chat(self, request):
        self.require(request, self.read_token)
        share = request.match_info["share"]
        if not SHARE_ID.fullmatch(share):
            raise web.HTTPNotFound()
        row = self.db.execute("SELECT login, expires FROM shares WHERE id = ?", (share,)).fetchone()
        if not row or row[1] <= time.time():
            raise web.HTTPNotFound()
        if not self.twitch_id or not (self.twitch_token or self.twitch_refresh):
            raise web.HTTPServiceUnavailable()
        login, _ = row
        if login not in self.channels and len(self.channels) >= 3:
            raise web.HTTPTooManyRequests()
        channel = self.channels.setdefault(login, Channel())
        if len(channel.subscribers) >= 16:
            raise web.HTTPTooManyRequests()
        queue = asyncio.Queue(maxsize=256)
        channel.subscribers.add(queue)
        if channel.task is None:
            channel.task = asyncio.create_task(self.twitch(login, channel))
        response = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        })
        try:
            await response.prepare(request)
            await response.write(b": connected\n\n")
            if channel.ready:
                await response.write(b'data: {"type":"ready"}\n\n')
            while self.subscribed(share, login):
                try:
                    event = await asyncio.wait_for(queue.get(), 10)
                    await response.write(b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n")
                except TimeoutError:
                    await response.write(b": keepalive\n\n")
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            channel.subscribers.discard(queue)
            if not channel.subscribers:
                self.channels.pop(login, None)
                channel.task.cancel()
                await asyncio.gather(channel.task, return_exceptions=True)
        return response

    def subscribed(self, share, login):
        record = self.db.execute("SELECT login, expires FROM shares WHERE id = ?", (share,)).fetchone()
        return bool(record and record[0] == login and record[1] > time.time())

    async def refresh_token(self, stale):
        async with self.refresh_lock:
            if self.twitch_token and self.twitch_token != stale:
                return
            if not self.twitch_refresh or not self.twitch_secret:
                raise OSError("Twitch chat user token expired")
            async with self.session.post("https://id.twitch.tv/oauth2/token", data={
                "grant_type": "refresh_token", "refresh_token": self.twitch_refresh,
                "client_id": self.twitch_id, "client_secret": self.twitch_secret,
            }) as response:
                if response.status != 200:
                    raise OSError("Twitch token refresh failed")
                tokens = await response.json()
            self.twitch_token = tokens["access_token"]
            self.twitch_refresh = tokens.get("refresh_token", self.twitch_refresh)

    async def twitch_identity(self, login):
        if not self.twitch_token:
            await self.refresh_token("")
        for _ in range(2):
            token = self.twitch_token
            async with self.session.get("https://id.twitch.tv/oauth2/validate",
                                        headers={"Authorization": f"OAuth {token}"}) as response:
                if response.status == 200:
                    identity = await response.json()
                    break
                if response.status != 401:
                    raise OSError("Twitch token validation failed")
            await self.refresh_token(token)
        else:
            raise OSError("Could not validate Twitch chat credentials")
        if identity.get("client_id") != self.twitch_id or "user:read:chat" not in identity.get("scopes", []):
            raise OSError("Twitch token requires the user:read:chat scope and matching client ID")
        headers = {"Authorization": f"Bearer {token}", "Client-Id": self.twitch_id}
        async with self.session.get(f"{HELIX}/users", params={"login": login}, headers=headers) as response:
            if response.status != 200:
                raise OSError("Twitch broadcaster lookup failed")
            users = (await response.json()).get("data", [])
        if not users:
            raise OSError("Twitch broadcaster is unavailable")
        return headers, identity["user_id"], users[0]["id"]

    async def twitch(self, login, channel):
        retry = 1
        while True:
            socket = None
            try:
                headers, reader, broadcaster = await self.twitch_identity(login)
                socket = await self.session.ws_connect(TWITCH_SOCKET)
                welcome = await socket.receive_json(timeout=10)
                session = welcome["payload"]["session"]
                if welcome["metadata"]["message_type"] != "session_welcome":
                    raise ValueError("Missing Twitch chat welcome")
                for kind in sorted(CHAT_EVENTS, key=lambda event: event != "channel.chat.message"):
                    async with self.session.post(f"{HELIX}/eventsub/subscriptions", headers=headers, json={
                        "type": kind, "version": "1",
                        "condition": {"broadcaster_user_id": broadcaster, "user_id": reader},
                        "transport": {"method": "websocket", "session_id": session["id"]},
                    }) as response:
                        if response.status != 202:
                            raise OSError(f"Twitch refused {kind} subscription ({response.status})")
                retry = 1
                channel.ready = True
                channel.publish({"type": "ready"})
                while True:
                    packet = await socket.receive_json(timeout=(session.get("keepalive_timeout_seconds") or 30) + 5)
                    message_type = packet["metadata"]["message_type"]
                    if message_type == "notification":
                        event = notification(packet["payload"])
                        if event:
                            channel.publish(event)
                    elif message_type == "revocation":
                        raise OSError("Twitch revoked the chat subscription")
                    elif message_type == "session_reconnect":
                        reconnect = packet["payload"]["session"]["reconnect_url"]
                        parsed = urlsplit(reconnect)
                        if parsed.scheme != "wss" or parsed.hostname != "eventsub.wss.twitch.tv":
                            raise ValueError("Unexpected Twitch reconnect host")
                        next_socket = await self.session.ws_connect(reconnect)
                        try:
                            session = (await next_socket.receive_json(timeout=10))["payload"]["session"]
                        except BaseException:
                            await next_socket.close()
                            raise
                        await socket.close()
                        socket = next_socket
            except (aiohttp.ClientError, OSError, TypeError, ValueError, KeyError, TimeoutError):
                log.warning("Twitch overlay chat unavailable or disconnected for %s", login)
                channel.ready = False
                channel.publish({"type": "unavailable"})
            finally:
                if socket is not None:
                    await socket.close()
            await asyncio.sleep(retry)
            retry = min(retry * 2, 60)


def create_app(service):
    app = web.Application(client_max_size=4096)
    app.cleanup_ctx.append(service.lifecycle)
    app.router.add_put("/internal/overlays/shares/{share}", service.register)
    app.router.add_get("/overlays/youtube/{video}/comments", service.comments)
    app.router.add_get("/overlays/chat/{share}/events", service.chat)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    service = OverlayService(
        os.getenv("GOONFLIX_OVERLAY_DB", "overlay-shares.sqlite3"),
        os.environ["GOONFLIX_OVERLAY_ADMIN_TOKEN"],
        os.getenv("GOONFLIX_OVERLAY_TOKEN", ""),
        os.getenv("YOUTUBE_DATA_API_KEY", ""),
        os.getenv("TWITCH_CLIENT_ID", ""),
        os.getenv("TWITCH_CHAT_USER_TOKEN", ""),
        os.getenv("TWITCH_CHAT_REFRESH_TOKEN", ""),
        os.getenv("TWITCH_CLIENT_SECRET", ""),
    )
    web.run_app(create_app(service), host="127.0.0.1", port=int(os.getenv("GOONFLIX_OVERLAY_PORT", "8781")),
                access_log=None)
