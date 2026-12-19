import ipaddress
import os
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from browser_requests import gf2_http_url

DIRECT = "gf2_direct"
SOCIAL = "gf2_social"
SOURCES = {DIRECT, SOCIAL}
REPLAY_OFF = "off"
REPLAY_ONCE = "once"
REPLAY_LOOP = "loop"
REPLAY_MODES = (REPLAY_OFF, REPLAY_ONCE, REPLAY_LOOP)


@dataclass
class Replay:
    mode: str
    replaying: bool = False


def default_replay(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    parts = parsed.path.strip("/").lower().split("/")
    first = parts[0]
    short_form = (
        (host in {"youtube.com", "www.youtube.com", "m.youtube.com"} and first == "shorts" and len(parts) == 2)
        or (host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"} and (
            (len(parts) == 3 and first.startswith("@") and parts[1] == "video")
            or (len(parts) == 2 and first == "t")
        ))
        or (host in {"vm.tiktok.com", "vt.tiktok.com"} and bool(first))
        or (host in {"instagram.com", "www.instagram.com", "m.instagram.com"}
            and first in {"reel", "reels"} and len(parts) == 2)
        or (host in {"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com", "fb.com"}
            and ((first in {"reel", "reels"} and len(parts) == 2)
                 or (len(parts) == 3 and parts[:2] == ["share", "r"])))
    )
    return REPLAY_ONCE if short_form else REPLAY_OFF


MAX_BYTES = 500_000_000


def is_direct_host(hostname):
    configured = os.getenv("GOONFLIX_GF2_DIRECT_HOST", "").strip().lower()
    return bool(configured and hostname == configured)


def source_type(url):
    parsed = urlsplit(url)
    if is_direct_host(parsed.hostname) or parsed.path.lower().endswith((".mp4", ".mkv", ".webm", ".m3u8")):
        return DIRECT
    return SOCIAL


def _is_public_address(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def prepare(url, kind):
    if gf2_http_url(url) != url:
        raise RuntimeError("GF2 requires one HTTP or HTTPS video URL.")
    parsed = urlsplit(url)
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        if not addresses or any(not _is_public_address(a[4][0]) for a in addresses):
            raise ValueError
    except (OSError, ValueError):
        raise RuntimeError("GF2 video host must resolve to a public address.") from None
    if kind == DIRECT:
        return url, None

    cache = tempfile.TemporaryDirectory(prefix="goonflix-gf2-")
    try:
        command = [
            sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist",
            "--no-plugin-dirs", "--max-filesize", str(MAX_BYTES),
            "--format", "bv*+ba/b", "--merge-output-format", "mp4", "--no-progress", "--output",
            str(Path(cache.name) / "video.%(ext)s"), "--", url,
        ]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=120, check=False)
        files = [p for p in Path(cache.name).iterdir() if p.is_file() and p.suffix != ".part"]
        if result.returncode or len(files) != 1 or not 0 < files[0].stat().st_size <= MAX_BYTES:
            raise RuntimeError("GF2 could not download a supported single video within 500 MB.")
        return files[0].resolve().as_uri(), cache
    except subprocess.TimeoutExpired:
        cache.cleanup()
        raise RuntimeError("GF2 video download timed out after two minutes.") from None
    except BaseException:
        cache.cleanup()
        raise
