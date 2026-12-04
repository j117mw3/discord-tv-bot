"""Resolve public Rumble watch and embed pages for direct VLC playback."""
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import re
import subprocess
from urllib.parse import urlencode, urlsplit, urlunsplit

RUMBLE = "https://rumble.com"
PAGE_HOSTS = {"rumble.com", "www.rumble.com"}
MEDIA_DOMAINS = ("rumble.com", "rmbl.ws", "rumble.cloud", "1a-1791.com")
EMBED = re.compile(r"/embed/([a-z0-9]+(?:\.[a-z0-9]+)?)/?", re.I)
WATCH = re.compile(r"/v[a-z0-9]+(?:-[a-z0-9._-]+)?\.html/?", re.I)


class RumbleError(RuntimeError):
    pass


class Superseded(RumbleError):
    pass


@dataclass(frozen=True)
class Playback:
    url: str
    title: str
    uploader: str


def handles(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (parsed.hostname in PAGE_HOSTS
                and not parsed.path.lower().endswith((".m3u8", ".mp4", ".webm", ".mkv")))
    except ValueError:
        return False


class EmbedFrame(HTMLParser):
    def __init__(self):
        super().__init__()
        self.video = None

    def handle_starttag(self, tag, attrs):
        if tag == "iframe":
            src = dict(attrs).get("src") or ""
            parsed = urlsplit(src)
            match = EMBED.fullmatch(parsed.path)
            if parsed.scheme == "https" and parsed.netloc.lower() in PAGE_HOSTS and match:
                self.video = match[1]


def _read_json(endpoint: str) -> dict:
    try:
        result = subprocess.run(
            ["curl", "--disable", "--fail", "--silent", "--show-error", "--proto", "=https",
             "--connect-timeout", "4", "--max-time", "7", "--max-filesize", "1048576", "--", endpoint],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        raise RumbleError("Rumble playback requires curl on the bot computer.") from None
    except (OSError, subprocess.TimeoutExpired):
        raise RumbleError("The bot could not reach Rumble in time.") from None
    if result.returncode or len(result.stdout) > 1048576:
        raise RumbleError("Rumble did not return playable stream information.") from None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise RumbleError("Rumble returned unreadable stream information.") from None
    if not isinstance(data, dict):
        raise RumbleError("Rumble returned unreadable stream information.")
    return data


def _format_url(formats) -> str | None:
    if isinstance(formats, dict):
        formats = formats.values()
    elif not isinstance(formats, list):
        return None
    for item in formats:
        candidate = item.get("url") if isinstance(item, dict) else None
        if not isinstance(candidate, str):
            continue
        try:
            parsed = urlsplit(candidate)
            host = parsed.hostname or ""
            if (parsed.scheme == "https" and parsed.port in (None, 443)
                    and not parsed.username and not parsed.password
                    and any(host == domain or host.endswith("." + domain) for domain in MEDIA_DOMAINS)):
                return candidate
        except ValueError:
            continue
    return None


def _display_text(value) -> str:
    return " ".join(value.split())[:180] if isinstance(value, str) else ""


def resolve(url: str) -> Playback:
    try:
        page = urlsplit(url)
        if (page.scheme not in {"http", "https"} or page.hostname not in PAGE_HOSTS
                or page.username or page.password or page.port not in (None, 80, 443)):
            raise ValueError
    except ValueError:
        raise RumbleError("Use a public Rumble video or embed link.") from None
    embed = EMBED.fullmatch(page.path)
    if embed:
        video = embed[1]
    elif WATCH.fullmatch(page.path):
        normalized = urlunsplit(("https", "rumble.com", page.path.rstrip("/"), "", ""))
        payload = _read_json(f"{RUMBLE}/api/Media/oembed.json?{urlencode({'url': normalized})}")
        frame = EmbedFrame()
        try:
            frame.feed(payload.get("html") or "")
        except (TypeError, ValueError):
            raise RumbleError("Rumble returned an invalid video embed.") from None
        if not frame.video:
            raise RumbleError("Rumble did not provide an embed for this video.")
        video = frame.video
    else:
        raise RumbleError("Use a public Rumble video or embed link.")
    data = _read_json(f"{RUMBLE}/embedJS/u3/?{urlencode({'request': 'video', 'ver': 2, 'v': video})}")
    formats = data.get("ua")
    if not isinstance(formats, dict):
        formats = {}
    media_url = _format_url(formats.get("hls"))
    if not media_url and data.get("live") != 2:
        media_url = _format_url(formats.get("mp4"))
    if not media_url:
        raise RumbleError("Rumble has no playable stream or replay for this video.")
    author = data.get("author")
    uploader = author.get("name") if isinstance(author, dict) else ""
    return Playback(media_url, _display_text(data.get("title")), _display_text(uploader))
