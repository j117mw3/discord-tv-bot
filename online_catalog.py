"""Metadata-only online shows. No media files or expiring playback URLs are stored."""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("tv_bot.online")
ROOT = Path(__file__).resolve().parent
SHOW_ID = "hells-kitchen-us"
SHOW_NAME = "Hell's Kitchen"
CHANNEL_ID = "UCt1fxPc6KaOeMxdhtUcEEEA"
PLAYLIST_IDS = """
PL4eV63y2JNDHuv-nZYPClsuBTbv5WgNgy
PL4eV63y2JNDGXBdJDfXkImw-eNeTihdjx
PL4eV63y2JNDFvzic4KceEJ8V34OO8rZlO
PL4eV63y2JNDHY4BrDwGjClm39HSCwGADI
PL4eV63y2JNDGurbkZIAnpXQtnm7ufJeOk
PL4eV63y2JNDGBL3Q6xBggRy1xaCASUFdt
PL4eV63y2JNDEOK7h_iBbOkgR30yDxqlZ6
PL4eV63y2JNDExrf3bpZtV3HLgTOMQoNQr
PL4eV63y2JNDHhjDG0bhftZluCmeqr8gfa
PL4eV63y2JNDGYJIi9djRN9R4l9bepf_v8
PL4eV63y2JNDFo34fgLF8eigiPU8Kks4Qm
PL4eV63y2JNDGd9x09LrUneci3J1PicE50
PL4eV63y2JNDFG79LN_37LHPjHZZID6aGB
PL4eV63y2JNDFz2Rs1UFMAtqu2XSLFBWMf
PL4eV63y2JNDGRylaowhNUc4Lg8pkmdDhj
PL4eV63y2JNDEeiixNosTCwO0qnYSVEfXt
PL4eV63y2JNDFLgCQSxjehhAskdQ2XZfxO
PL4eV63y2JNDHzwZ14CCVQuCD0SQOWLae_
PL4eV63y2JNDHO9F2LN9PQHTypA47LS2T1
PL4eV63y2JNDEsiao_5bfKuIydU5N59dJw
PL4eV63y2JNDG3mg3rj5qPOJIaswzVMtWt
PL4eV63y2JNDGNRUbK3UV4IAMIiHibXX-b
""".split()


def episode_id(season: int, number: int) -> str:
    return f"{SHOW_ID}:s{season:02d}e{number:02d}"


def _walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _request(url: str, data=None):
    headers = {"User-Agent": "Mozilla/5.0 (TVBot metadata catalog)"}
    if data is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=20) as response:
        return response.read().decode("utf-8")


def _text(value):
    if not isinstance(value, dict):
        return ""
    return value.get("content") or value.get("simpleText") or "".join(v.get("text", "") for v in value.get("runs", []))


def get_playlist_metadata(playlist_id: str) -> list[dict]:
    """Read a complete public playlist, including continuations, without resolving video streams.

    Supports both current YouTube lockups and the older playlist renderer. Empty,
    private, throttled or unrecognised pages raise, preserving the last good data.
    """
    page = _request("https://www.youtube.com/playlist?list=" + playlist_id)
    match = re.search(r"var ytInitialData = (.*?);</script>", page)
    if not match:
        raise ValueError("YouTube playlist metadata was not returned")
    initial = json.loads(match.group(1))
    config = {}
    for match in re.finditer(r"ytcfg.set\((\{.*?\})\);", page):
        try:
            config.update(json.loads(match.group(1)))
        except ValueError:
            pass
    # Verify playlist ownership, rather than trusting titles from arbitrary uploaders.
    owners = [node.get("browseId") for node in _walk(initial.get("sidebar", {})) if node.get("browseId")]
    if CHANNEL_ID not in owners:
        raise ValueError("Playlist owner could not be verified as the official Hell's Kitchen channel")
    data = initial.get("contents", {})
    entries = {}
    seen_tokens = set()
    for _ in range(30):
        tokens = []
        for node in _walk(data):
            old = node.get("playlistVideoRenderer")
            modern = node.get("lockupViewModel")
            if old:
                video_id, title = old.get("videoId"), _text(old.get("title"))
                length = _text(old.get("lengthText"))
            elif modern and modern.get("contentType") == "LOCKUP_CONTENT_TYPE_VIDEO":
                video_id = modern.get("contentId")
                title = _text(modern.get("metadata", {}).get("lockupMetadataViewModel", {}).get("title"))
                lengths = [n.get("text", "") for n in _walk(modern.get("contentImage", {})) if re.fullmatch(r"\d+(?::\d+){1,2}", str(n.get("text", "")))]
                length = lengths[0] if lengths else ""
            else:
                video_id = None
            if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                seconds = 0
                for part in length.split(":"):
                    seconds = seconds * 60 + int(part) if part.isdigit() else 0
                entries[video_id] = {"video_id": video_id, "title": title, "duration": seconds}
            command = node.get("continuationCommand", {})
            if command.get("token"):
                tokens.append(command["token"])
        if not tokens:
            break
        token = tokens[0]
        if token in seen_tokens:
            raise ValueError("Repeated YouTube continuation token")
        seen_tokens.add(token)
        context = config.get("INNERTUBE_CONTEXT")
        if not context:
            raise ValueError("Missing YouTube continuation context")
        data = json.loads(_request("https://www.youtube.com/youtubei/v1/browse", {"context": context, "continuation": token}))
        if set(data).issubset({"responseContext", "trackingParams"}) and data.get("responseContext"):
            break  # Current YouTube emits an empty continuation at the end of short playlists.
        if not any(data.get(k) for k in ("onResponseReceivedActions", "onResponseReceivedEndpoints", "onResponseReceivedCommands")):
            raise ValueError("YouTube continuation did not contain playlist entries")
    else:
        raise ValueError("Playlist pagination exceeded safety limit")
    if not entries:
        raise ValueError("Empty or unrecognised YouTube playlist")
    return list(entries.values())


def match_upload(entry: dict, season: int) -> int | None:
    title = entry.get("title", "")
    # These two uploads are complete long finales, each a SINGLE episode in the
    # pinned TVmaze aired-order guide. Reviewed against the guide summaries.
    finales = {(1, "YKfrJxUdfH8"): 10, (2, "FVbkx6VS6IE"): 10}
    if (season, entry.get("video_id")) in finales and 65 * 60 < entry.get("duration", 0) < 90 * 60:
        return finales[(season, entry["video_id"])]
    # Reject collections, abbreviated clips, combined episodes and ambiguous titles.
    if re.search(r"marathon|full season|#short|trailer|\bclips?\b|episodes?\s*\d+\s*(?:&|,|and|[-–])\s*\d+", title, re.I):
        return None
    match = re.search(r"Season\s*(\d+)\s*[-–:|]?\s*Ep(?:isode)?\.?\s*(\d+)\b", title, re.I)
    if not match or int(match[1]) != season:
        return None
    duration = entry.get("duration", 0)
    if not 25 * 60 <= duration <= 65 * 60:
        return None
    return int(match[2])


def aired_guide(rows: list[dict], now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    result = []
    for row in rows:
        season, number = row.get("season"), row.get("number")
        if not isinstance(season, int) or not isinstance(number, int) or season < 1 or number < 1:
            continue
        try:
            # TVmaze supplies an offset-aware air timestamp, including New York DST.
            aired = datetime.fromisoformat(str(row["airstamp"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, TypeError):
            continue
        if aired <= now:
            result.append({"id": episode_id(season, number), "season": season, "number": number,
                           "title": row.get("name") or f"Episode {number}", "airstamp": row["airstamp"],
                           "video_id": "", "url": "", "availability": "unavailable", "verified_at": None})
    return sorted(result, key=lambda e: (e["season"], e["number"]))


class Catalog:
    def __init__(self, root: Path = ROOT):
        self.root = Path(root)
        self.lock = threading.RLock()
        self.refresh_lock = threading.Lock()
        self.data = {}
        for name in ("online_shows_cache.json", "hells_kitchen_seed.json"):
            try:
                candidate = json.loads((self.root / name).read_text(encoding="utf-8"))
                self.validate(candidate)
                self.data = candidate
                break
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue

    @staticmethod
    def validate(data):
        if not isinstance(data, dict):
            raise ValueError("Invalid online show catalog")
        if data.get("schema_version") != 1 or data.get("show_id") != SHOW_ID or not data.get("episodes"):
            raise ValueError("Invalid online show catalog")
        seen = set()
        for ep in data["episodes"]:
            if not isinstance(ep, dict) or not isinstance(ep.get("season"), int) or not isinstance(ep.get("number"), int):
                raise ValueError("Invalid episode record")
            if ep["season"] < 1 or ep["number"] < 1 or not isinstance(ep.get("title"), str):
                raise ValueError("Invalid episode fields")
            if ep["id"] != episode_id(ep["season"], ep["number"]) or ep["id"] in seen:
                raise ValueError("Invalid or duplicate episode identity")
            seen.add(ep["id"])
            if ep.get("url") and ep["url"] != "https://www.youtube.com/watch?v=" + ep["video_id"]:
                raise ValueError("Invalid episode source URL")
            if ep.get("video_id") and not re.fullmatch(r"[A-Za-z0-9_-]{11}", ep["video_id"]):
                raise ValueError("Invalid episode video ID")

    def episodes(self) -> list[dict]:
        with self.lock:
            return copy.deepcopy(self.data.get("episodes", []))

    def get(self, identity: str) -> dict | None:
        return next((e for e in self.episodes() if e["id"] == identity), None)

    def context(self, identity: str) -> dict:
        if not self.get(identity):
            raise ValueError("Online episode is no longer in the catalog")
        return {"show_id": SHOW_ID, "episode_id": identity}

    def adjacent(self, identity: str, direction: int = 1) -> dict | None:
        episodes = self.episodes()
        index = next((i for i, e in enumerate(episodes) if e["id"] == identity), None)
        if index is None:
            return None
        candidates = episodes[index + 1:] if direction > 0 else reversed(episodes[:index])
        return next((e for e in candidates if e.get("url")), None)

    def refresh(self, *, force=False, guide_fetch=None, playlist_fetch=None):
        if not self.refresh_lock.acquire(blocking=False):
            return False
        try:
            if not force and time.time() - self.data.get("refreshed_at", 0) < 86400:
                return False
            guide_fetch = guide_fetch or (lambda: json.loads(_request("https://api.tvmaze.com/shows/253/episodes")))
            playlist_fetch = playlist_fetch or get_playlist_metadata
            episodes = aired_guide(guide_fetch())
            if not episodes:
                raise ValueError("Empty episode guide; retaining previous catalog")
            old = {e["id"]: e for e in self.episodes()}
            by_key = {(e["season"], e["number"]): e for e in episodes}
            rejected, errors, sources = [], [], {}
            for season, playlist in enumerate(PLAYLIST_IDS, 1):
                sources[str(season)] = "https://www.youtube.com/playlist?list=" + playlist
                try:
                    entries = playlist_fetch(playlist)
                    if not entries:
                        raise ValueError("Empty playlist result")
                except Exception as exc:
                    errors.append(f"Season {season}: {exc}")
                    for ep in episodes:
                        if ep["season"] == season and ep["id"] in old:
                            for field in ("video_id", "url", "availability", "verified_at"):
                                ep[field] = old[ep["id"]].get(field)
                    continue
                for entry in entries:
                    number = match_upload(entry, season)
                    ep = by_key.get((season, number))
                    if ep is None:
                        rejected.append({"season": season, **entry})
                    elif not ep["url"]:
                        ep.update(video_id=entry["video_id"], url="https://www.youtube.com/watch?v=" + entry["video_id"],
                                  availability="listed", verified_at=datetime.now(timezone.utc).isoformat())
            if len(errors) == len(PLAYLIST_IDS):
                raise ValueError("All YouTube playlist requests failed; retaining previous catalog")
            candidate = {"schema_version": 1, "show_id": SHOW_ID, "name": SHOW_NAME, "refreshed_at": time.time(),
                         "attribution": "Episode data: TVmaze (CC BY-SA). https://www.tvmaze.com/shows/253/hells-kitchen",
                         "sources": sources, "episodes": episodes, "rejected_uploads": rejected, "refresh_errors": errors}
            self.validate(candidate)
            target = self.root / "online_shows_cache.json"
            temp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                temp.write_text(json.dumps(candidate, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
            with self.lock:
                self.data = candidate
            return True
        finally:
            self.refresh_lock.release()


def display(ep: dict) -> str:
    return f"{SHOW_NAME} · S{ep['season']:02d}E{ep['number']:02d} · {ep['title']}"


catalog = Catalog()
