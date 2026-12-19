from __future__ import annotations

"""TheIntroDB integration for Discord TV Bot.

This module is intentionally dependency-free. It uses:
- TheIntroDB v3 `/media` endpoint for segment timestamps.
- TVmaze's no-key endpoint as a best-effort way to discover IMDb/TVDB IDs.
- Local JSON caches so playback does not spam web requests.

Only TV episodes are supported here. Movies, YouTube, Spotify, and direct streams
are deliberately ignored by core.py before this module is called.
"""

import difflib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

THEINTRODB_API_BASE = os.getenv("THEINTRODB_API_BASE", "https://api.theintrodb.org/v3").rstrip("/")
TVMAZE_API_BASE = os.getenv("TVMAZE_API_BASE", "https://api.tvmaze.com").rstrip("/")
THEINTRODB_API_KEY = os.getenv("THEINTRODB_API_KEY", "").strip()

IDS_FILE = os.getenv("TV_INTRODB_IDS_FILE", "introdb_show_ids.json")
SHOW_ID_CACHE_FILE = os.getenv("TV_INTRODB_SHOW_ID_CACHE_FILE", "introdb_show_id_cache.json")
TVMAZE_EPISODE_CACHE_FILE = os.getenv("TV_INTRODB_TVMAZE_EPISODE_CACHE_FILE", "introdb_tvmaze_episode_cache.json")
SEGMENT_CACHE_FILE = os.getenv("TV_INTRODB_SEGMENT_CACHE_FILE", "introdb_segments_cache.json")
REQUEST_TIMEOUT_SECONDS = float(os.getenv("TV_INTRODB_TIMEOUT_SECONDS", "8") or 8)

SEGMENT_CACHE_OK_SECONDS = int(float(os.getenv("TV_INTRODB_SEGMENT_CACHE_SECONDS", str(30 * 24 * 3600)) or (30 * 24 * 3600)))
SEGMENT_CACHE_EMPTY_SECONDS = int(float(os.getenv("TV_INTRODB_EMPTY_CACHE_SECONDS", str(7 * 24 * 3600)) or (7 * 24 * 3600)))
SHOW_ID_CACHE_SECONDS = int(float(os.getenv("TV_INTRODB_SHOW_ID_CACHE_SECONDS", str(90 * 24 * 3600)) or (90 * 24 * 3600)))

USER_AGENT = "DiscordTVBot-TheIntroDB/1.0 (+local-personal-media)"

_CACHE_LOCK = threading.RLock()


def _now() -> float:
    return time.time()


def _read_json_file(path: str | Path, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json_file(path: str | Path, data: Any) -> None:
    tmp = str(path) + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _clean_title_key(value: str) -> str:
    text = str(value or "").strip().lower()
    text = text.replace("&", " and ").replace("+", " and ")
    text = re.sub(r"[’']", "", text)
    text = re.sub(r"\b(?:complete|season\s+\d+|s\s*\d+)\b.*$", "", text, flags=re.I)
    text = re.sub(r"\b(?:2160p|1440p|1080p|720p|480p|360p|web[- ]?dl|webrip|bluray|hdtv|x26[45]|hevc|aac)\b.*$", "", text, flags=re.I)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _clean_title_key_variants(value: str) -> set[str]:
    """Return match keys with and without harmless year clutter.

    Folder names often include a release/remake year, e.g.
    ``The Amazing World of Gumball (2011)``. Manual ID files and metadata caches
    may store the same show as ``The Amazing World of Gumball``. Check both so
    IntroDB matching does not fail just because one side kept the year.
    """
    raw = str(value or "").strip()
    variants = {raw}
    variants.add(re.sub(r"\((?:19|20)\d{2}\)", " ", raw))
    variants.add(re.sub(r"\b(?:19|20)\d{2}\b", " ", raw))

    result = {_clean_title_key(item) for item in variants}
    return {item for item in result if item}


def _request_json(url: str) -> Tuple[int, Any]:
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if THEINTRODB_API_KEY and "api.theintrodb.org" in url:
        headers["Authorization"] = f"Bearer {THEINTRODB_API_KEY}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status = int(getattr(response, "status", 200) or 200)
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {}
        return int(getattr(e, "code", 0) or 0), parsed

    if not raw.strip():
        return status, None
    try:
        return status, json.loads(raw)
    except Exception:
        return status, raw


def _coerce_int(value: Any) -> Optional[int]:
    try:
        if value is None or value == "":
            return None
        parsed = int(str(value).strip())
        return parsed if parsed > 0 else None
    except Exception:
        return None


def _coerce_imdb(value: Any) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"tt\d{7,8}", text):
        return text
    return ""


def _normalize_ids(raw: Any) -> Dict[str, Any]:
    """Normalize many possible manual/cache ID shapes."""
    result: Dict[str, Any] = {}

    if isinstance(raw, str):
        imdb = _coerce_imdb(raw)
        if imdb:
            result["imdb_id"] = imdb
            return result
        num = _coerce_int(raw)
        if num:
            result["tmdb_id"] = num
            return result

    if isinstance(raw, int):
        if raw > 0:
            result["tmdb_id"] = raw
        return result

    if not isinstance(raw, dict):
        return result

    for key in ("tvmaze_id", "tvmazeId", "tvmaze", "maze_id", "id"):
        value = _coerce_int(raw.get(key))
        if value:
            result["tvmaze_id"] = value
            break

    # Direct fields.
    for key in ("tmdb_id", "tmdbId", "tmdb", "themoviedb", "theMovieDb"):
        value = _coerce_int(raw.get(key))
        if value:
            result["tmdb_id"] = value
            break

    for key in ("imdb_id", "imdbId", "imdb"):
        value = _coerce_imdb(raw.get(key))
        if value:
            result["imdb_id"] = value
            break

    for key in ("tvdb_id", "tvdbId", "tvdb", "thetvdb", "theTvDb"):
        value = _coerce_int(raw.get(key))
        if value:
            result["tvdb_id"] = value
            break

    # Nested externals, especially TVmaze-style caches.
    externals = raw.get("externals") if isinstance(raw.get("externals"), dict) else {}
    if externals:
        if "imdb_id" not in result:
            imdb = _coerce_imdb(externals.get("imdb"))
            if imdb:
                result["imdb_id"] = imdb
        if "tvdb_id" not in result:
            tvdb = _coerce_int(externals.get("thetvdb") or externals.get("tvdb"))
            if tvdb:
                result["tvdb_id"] = tvdb
        if "tmdb_id" not in result:
            tmdb = _coerce_int(externals.get("tmdb") or externals.get("themoviedb"))
            if tmdb:
                result["tmdb_id"] = tmdb

    name = str(raw.get("name") or raw.get("title") or "").strip()
    if name:
        result["matched_name"] = name

    source = str(raw.get("source") or "").strip()
    if source:
        result["source"] = source

    return result


def _lookup_manual_ids(show_name: str) -> Dict[str, Any]:
    manual = _read_json_file(IDS_FILE, {})
    if not isinstance(manual, dict):
        return {}

    wanted_keys = _clean_title_key_variants(show_name)
    for key, value in manual.items():
        if not (_clean_title_key_variants(str(key)) & wanted_keys):
            continue
        ids = _normalize_ids(value)
        if ids:
            ids.setdefault("matched_name", str(key))
            ids.setdefault("source", "manual")
            return ids
    return {}


def _lookup_metadata_cache_ids(show_name: str) -> Dict[str, Any]:
    wanted_keys = _clean_title_key_variants(show_name)
    candidates = [
        "show_metadata_cache.json",
        "tvmaze_metadata_cache.json",
        "metadata_cache.json",
    ]

    for filename in candidates:
        raw = _read_json_file(filename, {})
        if not isinstance(raw, dict):
            continue

        # Common shape: {"Show Name": {metadata...}}
        for key, value in raw.items():
            if not (_clean_title_key_variants(str(key)) & wanted_keys):
                continue
            ids = _normalize_ids(value)
            if ids:
                ids.setdefault("matched_name", str(key))
                ids.setdefault("source", filename)
                return ids

        # Some generated caches may store a list under a top-level key.
        for list_key in ("shows", "items", "results"):
            items = raw.get(list_key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_name = str(item.get("name") or item.get("title") or "")
                if not (_clean_title_key_variants(item_name) & wanted_keys):
                    continue
                ids = _normalize_ids(item)
                if ids:
                    ids.setdefault("matched_name", item_name)
                    ids.setdefault("source", filename)
                    return ids
    return {}


def _lookup_tvmaze_ids(show_name: str) -> Dict[str, Any]:
    query = urllib.parse.urlencode({"q": show_name})
    url = f"{TVMAZE_API_BASE}/singlesearch/shows?{query}"
    status, body = _request_json(url)
    if status < 200 or status >= 300 or not isinstance(body, dict):
        return {}

    externals = body.get("externals") if isinstance(body.get("externals"), dict) else {}
    ids = _normalize_ids({
        "id": body.get("id"),
        "name": body.get("name"),
        "externals": externals,
        "source": "tvmaze",
    })
    return ids


def get_show_ids(show_name: str) -> Dict[str, Any]:
    """Return preferred IDs for a show: TMDB first, then IMDb, then TVDB."""
    show_name = str(show_name or "").strip()
    if not show_name:
        return {}

    manual = _lookup_manual_ids(show_name)
    if manual:
        return manual

    cache_key = _clean_title_key(show_name)
    with _CACHE_LOCK:
        cache = _read_json_file(SHOW_ID_CACHE_FILE, {})
        cached = cache.get(cache_key) if isinstance(cache, dict) else None
        if isinstance(cached, dict):
            fetched_at = float(cached.get("fetched_at") or 0.0)
            ids = _normalize_ids(cached.get("ids"))
            if ids and _now() - fetched_at < SHOW_ID_CACHE_SECONDS:
                ids.setdefault("source", cached.get("source") or "show_id_cache")
                return ids

    ids = _lookup_metadata_cache_ids(show_name)
    source = str(ids.get("source") or "metadata_cache") if ids else ""
    if not ids:
        ids = _lookup_tvmaze_ids(show_name)
        source = str(ids.get("source") or "tvmaze") if ids else ""

    with _CACHE_LOCK:
        cache = _read_json_file(SHOW_ID_CACHE_FILE, {})
        if not isinstance(cache, dict):
            cache = {}
        cache[cache_key] = {
            "show_name": show_name,
            "ids": ids,
            "source": source,
            "fetched_at": _now(),
        }
        _write_json_file(SHOW_ID_CACHE_FILE, cache)

    return ids


def _parse_sxe(text: str) -> Optional[Tuple[int, int, str]]:
    normalized = str(text or "").replace("\\", "/")
    patterns = [
        # S03E02, S03.E02, S03 - E02, S03E02E03
        (r"\bs\s*0*(\d{1,3})\s*[._\- ]*e\s*0*(\d{1,4})\b", "sxxeyy"),
        # Curb Your Enthusiasm Season 2 Episode 01 - The Car Salesman
        (r"\bseason\s*0*(\d{1,3})\D{0,20}episode\s*0*(\d{1,4})\b", "season_episode"),
        (r"\bseason\s*0*(\d{1,3})\D{0,20}ep\.?\s*0*(\d{1,4})\b", "season_ep"),
        # 3x02 / 03x002
        (r"\b0*(\d{1,3})\s*x\s*0*(\d{1,4})\b", "1x02"),
    ]
    for pattern, method in patterns:
        match = re.search(pattern, normalized, flags=re.I)
        if not match:
            continue
        season = _coerce_int(match.group(1))
        episode = _coerce_int(match.group(2))
        if season and episode:
            return season, episode, method
    return None


def _path_parts_for_matching(path: Path) -> List[str]:
    # Path.parts on Linux does not split Windows-style backslash paths, so split
    # manually. This makes paths like X:\Shows\Name\Season 4\S04E01.mkv parse
    # correctly even when the bot is running on Linux.
    raw = str(path or "").replace("\\", "/")
    return [part for part in raw.split("/") if part]


def _filename_stem_for_matching(path: Path) -> str:
    parts = _path_parts_for_matching(path)
    filename = parts[-1] if parts else str(path or "")
    return Path(filename).stem


def _season_from_path_parts(path: Path) -> Optional[int]:
    for part in reversed(_path_parts_for_matching(path)[:-1]):
        cleaned = str(part or "").replace("_", " ").replace(".", " ")
        match = re.search(r"\b(?:season|series)\s*0*(\d{1,3})\b", cleaned, flags=re.I)
        if match:
            return _coerce_int(match.group(1))
        match = re.fullmatch(r"\s*s\s*0*(\d{1,3})\s*", cleaned, flags=re.I)
        if match:
            return _coerce_int(match.group(1))
    return None


def _strip_release_junk(value: str) -> str:
    text = str(value or "")
    text = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", text)
    # Remove parenthesized release/quality tags. A plain year is harmless for the
    # title-key path and gets removed by title hint cleanup when needed.
    text = re.sub(
        r"\((?=[^)]*(?:\d{3,4}p|web[- ]?dl|webrip|bluray|brrip|hdtv|x26[45]|h\.?26[45]|hevc|eac3|aac|proper|repack|extended|uncut))[^)]*\)",
        " ",
        text,
        flags=re.I,
    )
    text = text.replace("_", " ").replace(".", " ")
    text = re.sub(
        r"\b(?:2160p|1440p|1080p|720p|480p|360p|web[- ]?dl|webrip|bluray|brrip|hdtv|hdrip|x26[45]|h\.?26[45]|hevc|eac3|aac|6ch|5\.1|proper|repack|mnkyddl|tgx|galaxytv)\b.*$",
        " ",
        text,
        flags=re.I,
    )
    return re.sub(r"\s+", " ", text).strip(" -–—:_")


def _episode_marker_from_filename(path: Path) -> Optional[int]:
    candidates = _episode_number_candidates_from_filename(path)
    return candidates[0][0] if candidates else None


def _episode_number_candidates_from_filename(path: Path) -> List[Tuple[int, str]]:
    """Return likely absolute/episode numbers from messy filenames.

    This catches common loose names that do not have SxxEyy markers:
    - Batman Beyond - 14 - Splicers   [DarkDream]
    - 05 Snowblind
    - Episode 01 - The Car Salesman
    """
    stem = _strip_release_junk(_filename_stem_for_matching(path))
    candidates: List[Tuple[int, str]] = []

    def add(value: Any, method: str) -> None:
        number = _coerce_int(value)
        if not number:
            return
        # Do not treat title years as episode numbers.
        if 1900 <= number <= 2099:
            return
        if number > 2500:
            return
        item = (number, method)
        if item not in candidates:
            candidates.append(item)

    patterns = [
        (r"\b(?:episode|ep)\.?\s*0*(\d{1,4})\b", "episode_marker"),
        (r"\be\s*0*(\d{1,4})\b", "e_marker"),
        # Batman Beyond - 14 - Splicers
        (r"(?:^|[-–—:])\s*0*(\d{1,4})\s*(?:[-–—:]|$)", "dash_number"),
        # 05 Snowblind
        (r"^\s*0*(\d{1,4})\b", "leading_number"),
    ]
    for pattern, method in patterns:
        for match in re.finditer(pattern, stem, flags=re.I):
            add(match.group(1), method)

    return candidates


def _episode_title_hint_from_filename(path: Path, show_name: str = "") -> str:
    text = _strip_release_junk(_filename_stem_for_matching(path))

    # Remove the show name prefix when the file starts with it.
    show_variants = [str(show_name or "").strip()]
    show_no_year = re.sub(r"\((?:19|20)\d{2}\)", " ", show_variants[0]) if show_variants[0] else ""
    if show_no_year and show_no_year not in show_variants:
        show_variants.append(show_no_year)
    for show in show_variants:
        if not show:
            continue
        show_pattern = re.escape(show.strip())
        show_pattern = re.sub(r"\\\s+", r"[ ._\-–—]+", show_pattern)
        text = re.sub(rf"^\s*{show_pattern}\s*[-–—:_]*\s*", " ", text, flags=re.I)

    # Remove explicit episode markers.
    text = re.sub(r"\bs\s*0*\d{1,3}\s*[._\- ]*e\s*0*\d{1,4}(?:\s*e\s*0*\d{1,4})?\b", " ", text, flags=re.I)
    text = re.sub(r"\bseason\s*0*\d{1,3}\D{0,20}(?:episode|ep\.?)\s*0*\d{1,4}\b", " ", text, flags=re.I)
    text = re.sub(r"\b0*\d{1,3}\s*x\s*0*\d{1,4}\b", " ", text, flags=re.I)

    # Remove loose absolute numbers at the start or between dashes.
    text = re.sub(r"^\s*0*\d{1,4}\s*[-–—:_]*\s*", " ", text)
    text = re.sub(r"^.*?[-–—:]\s*0*\d{1,4}\s*[-–—:]\s*", " ", text)

    text = re.sub(r"\((?:19|20)\d{2}\)", " ", text)
    text = re.sub(r"\b(?:19|20)\d{2}\b", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -–—:_")
    return text[:120]


def _simple_title_key(value: str) -> str:
    text = str(value or "").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _title_similarity(left: str, right: str) -> float:
    left_key = _simple_title_key(left)
    right_key = _simple_title_key(right)
    if not left_key or not right_key:
        return 0.0
    if left_key == right_key:
        return 1.0

    left_tokens = set(left_key.split())
    right_tokens = set(right_key.split())
    token_score = 0.0
    if left_tokens and right_tokens:
        token_score = len(left_tokens & right_tokens) / max(1, len(left_tokens | right_tokens))

    ratio = difflib.SequenceMatcher(None, left_key, right_key).ratio()
    return max(token_score, ratio)


def _lookup_tvmaze_episode_rows(show_name: str) -> List[Dict[str, Any]]:
    show_name = str(show_name or "").strip()
    if not show_name:
        return []

    cache_key = _clean_title_key(show_name)
    with _CACHE_LOCK:
        cache = _read_json_file(TVMAZE_EPISODE_CACHE_FILE, {})
        cached = cache.get(cache_key) if isinstance(cache, dict) else None
        if isinstance(cached, dict):
            fetched_at = float(cached.get("fetched_at") or 0.0)
            rows = cached.get("episodes")
            if isinstance(rows, list) and _now() - fetched_at < SHOW_ID_CACHE_SECONDS:
                return [dict(row) for row in rows if isinstance(row, dict)]

    query = urllib.parse.urlencode({"q": show_name, "embed": "episodes"})
    url = f"{TVMAZE_API_BASE}/singlesearch/shows?{query}"
    status, body = _request_json(url)
    if status < 200 or status >= 300 or not isinstance(body, dict):
        return []

    embedded = body.get("_embedded") if isinstance(body.get("_embedded"), dict) else {}
    raw_episodes = embedded.get("episodes") if isinstance(embedded.get("episodes"), list) else []

    rows: List[Dict[str, Any]] = []
    for item in raw_episodes:
        if not isinstance(item, dict):
            continue
        season = _coerce_int(item.get("season"))
        episode = _coerce_int(item.get("number"))
        if not season or not episode or season <= 0:
            continue
        rows.append(
            {
                "absolute": len(rows) + 1,
                "season": season,
                "episode": episode,
                "title": str(item.get("name") or "").strip(),
                "airdate": str(item.get("airdate") or "").strip(),
                "tvmaze_id": _coerce_int(item.get("id")) or 0,
            }
        )

    with _CACHE_LOCK:
        cache = _read_json_file(TVMAZE_EPISODE_CACHE_FILE, {})
        if not isinstance(cache, dict):
            cache = {}
        cache[cache_key] = {
            "show_name": show_name,
            "tvmaze_id": _coerce_int(body.get("id")) or 0,
            "matched_name": str(body.get("name") or "").strip(),
            "episodes": rows,
            "fetched_at": _now(),
        }
        _write_json_file(TVMAZE_EPISODE_CACHE_FILE, cache)

    return rows


def _map_absolute_episode_via_tvmaze(
    show_name: str,
    absolute_episode: Optional[int],
    title_hint: str = "",
) -> Optional[Dict[str, Any]]:
    rows = _lookup_tvmaze_episode_rows(show_name)
    if not rows:
        return None

    best: Optional[Dict[str, Any]] = None
    best_score = 0.0
    if title_hint:
        for row in rows:
            score = _title_similarity(title_hint, str(row.get("title") or ""))
            if score > best_score:
                best = row
                best_score = score

        if best is not None and best_score >= 0.72:
            return {
                "season": int(best["season"]),
                "episode": int(best["episode"]),
                "method": "tvmaze_title_match",
                "title_hint": title_hint,
                "matched_title": best.get("title") or "",
                "title_score": round(best_score, 3),
                "absolute_episode": int(best.get("absolute") or 0),
            }

    if absolute_episode and 1 <= int(absolute_episode) <= len(rows):
        row = rows[int(absolute_episode) - 1]
        row_score = _title_similarity(title_hint, str(row.get("title") or "")) if title_hint else 0.0
        # If the absolute number points at a title that does not match but a
        # different TVmaze episode does, trust the title. This helps with files
        # that use DVD/order or absolute numbering mixed with episode names.
        if title_hint and best is not None and best_score >= 0.55 and row_score < 0.35:
            return {
                "season": int(best["season"]),
                "episode": int(best["episode"]),
                "method": "tvmaze_title_match_loose",
                "title_hint": title_hint,
                "matched_title": best.get("title") or "",
                "title_score": round(best_score, 3),
                "absolute_episode": int(best.get("absolute") or 0),
            }
        return {
            "season": int(row["season"]),
            "episode": int(row["episode"]),
            "method": "tvmaze_absolute_index",
            "title_hint": title_hint,
            "matched_title": row.get("title") or "",
            "title_score": round(row_score, 3) if title_hint else 0,
            "absolute_episode": int(absolute_episode),
        }

    if title_hint and best is not None and best_score >= 0.55:
        return {
            "season": int(best["season"]),
            "episode": int(best["episode"]),
            "method": "tvmaze_title_match_no_number",
            "title_hint": title_hint,
            "matched_title": best.get("title") or "",
            "title_score": round(best_score, 3),
            "absolute_episode": int(best.get("absolute") or 0),
        }

    return None


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve(strict=False) == right.resolve(strict=False)
    except Exception:
        return str(left) == str(right)


def detect_episode_info(
    show_name: str,
    episode_path: str | Path,
    episodes: Iterable[str | Path] | None = None,
    episode_index: int = 0,
) -> Optional[Dict[str, Any]]:
    """Best-effort local filename/path parser for season + episode.

    Safety rule: if a season cannot be identified from the filename/path, return
    None instead of guessing. If a season folder exists but filenames use absolute
    show numbers (common for anime), use the episode's ordinal inside that season
    group instead of the absolute number.
    """
    path = Path(episode_path)
    full_text = str(path).replace("\\", "/")

    parsed = _parse_sxe(full_text)
    if parsed:
        season, episode, method = parsed
        return {
            "season": season,
            "episode": episode,
            "method": method,
            "show_name": show_name,
            "episode_path": str(path),
        }

    season = _season_from_path_parts(path)
    title_hint = _episode_title_hint_from_filename(path, show_name)
    if not season:
        # No season folder or SxxEyy marker. Try to map loose/absolute filenames
        # through TVmaze, e.g. "Batman Beyond - 14 - Splicers" or "05 Snowblind".
        for absolute_episode, marker_method in _episode_number_candidates_from_filename(path):
            mapped = _map_absolute_episode_via_tvmaze(show_name, absolute_episode, title_hint)
            if mapped:
                return {
                    **mapped,
                    "method": f"{mapped.get('method')}_{marker_method}",
                    "show_name": show_name,
                    "episode_path": str(path),
                }

        mapped = _map_absolute_episode_via_tvmaze(show_name, None, title_hint) if title_hint else None
        if mapped:
            return {
                **mapped,
                "show_name": show_name,
                "episode_path": str(path),
            }

        return None

    # Prefer ordinal inside the season group. This handles files named with
    # absolute numbering, e.g. Bleach/Season 04/Bleach 68.mkv -> S04E01-ish in
    # the local season folder order, instead of incorrectly querying S04E68.
    episode_list = [Path(ep) for ep in (episodes or [])]
    same_season: List[Path] = []
    for candidate in episode_list:
        if _season_from_path_parts(candidate) == season:
            same_season.append(candidate)

    for idx, candidate in enumerate(same_season, start=1):
        if _same_path(candidate, path):
            return {
                "season": season,
                "episode": idx,
                "method": "season_folder_ordinal",
                "show_name": show_name,
                "episode_path": str(path),
            }

    # Last resort inside a known season: if the file itself says Episode 05,
    # or uses loose names like "05 Snowblind", trust it once season is known.
    for ep_marker, marker_method in _episode_number_candidates_from_filename(path):
        return {
            "season": season,
            "episode": ep_marker,
            "method": f"season_folder_{marker_method}",
            "title_hint": title_hint,
            "show_name": show_name,
            "episode_path": str(path),
        }

    safe_index = max(0, int(episode_index or 0)) + 1
    return {
        "season": season,
        "episode": safe_index,
        "method": "season_folder_current_index_fallback",
        "show_name": show_name,
        "episode_path": str(path),
    }


def _segment_cache_key(ids: Dict[str, Any], season: int, episode: int, duration_ms: int = 0) -> str:
    if ids.get("tmdb_id"):
        prefix = f"tmdb:{ids['tmdb_id']}"
    elif ids.get("imdb_id"):
        prefix = f"imdb:{ids['imdb_id']}"
    elif ids.get("tvdb_id"):
        prefix = f"tvdb:{ids['tvdb_id']}"
    else:
        prefix = "unknown"
    dur = int(duration_ms or 0)
    return f"{prefix}:s{season}:e{episode}:d{dur}" if dur > 0 else f"{prefix}:s{season}:e{episode}"


def _normalize_segment_collection(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    segments: List[Dict[str, Any]] = []

    for segment_type in ("intro", "recap", "credits", "preview"):
        raw_items = body.get(segment_type)
        if not isinstance(raw_items, list):
            continue
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            start_ms = item.get("start_ms")
            end_ms = item.get("end_ms")
            if start_ms is None:
                start_ms = 0
            try:
                start_ms_i = max(0, int(start_ms))
            except Exception:
                continue
            end_ms_i: Optional[int]
            if end_ms is None:
                end_ms_i = None
            else:
                try:
                    end_ms_i = max(0, int(end_ms))
                except Exception:
                    continue
                if end_ms_i <= start_ms_i:
                    continue

            label = "outro" if segment_type == "credits" else segment_type
            segments.append(
                {
                    "type": segment_type,
                    "label": label,
                    "start_ms": start_ms_i,
                    "end_ms": end_ms_i,
                    "confidence": item.get("confidence"),
                    "submission_count": item.get("submission_count"),
                    "key": f"{segment_type}:{idx}:{start_ms_i}:{end_ms_i}",
                }
            )

    segments.sort(key=lambda item: (int(item.get("start_ms") or 0), str(item.get("type") or "")))
    return segments


def _fetch_theintrodb_segments(ids: Dict[str, Any], season: int, episode: int, duration_ms: int = 0) -> Tuple[int, Any, str]:
    params: Dict[str, Any] = {
        "season": int(season),
        "episode": int(episode),
    }
    if ids.get("tmdb_id"):
        params["tmdb_id"] = int(ids["tmdb_id"])
    elif ids.get("imdb_id"):
        params["imdb_id"] = str(ids["imdb_id"])
    elif ids.get("tvdb_id"):
        params["tvdb_id"] = int(ids["tvdb_id"])
    else:
        return 0, {}, ""

    if duration_ms and int(duration_ms) > 0:
        params["duration_ms"] = int(duration_ms)

    url = f"{THEINTRODB_API_BASE}/media?{urllib.parse.urlencode(params)}"
    status, body = _request_json(url)
    return status, body, url


def get_segments_for_episode(
    show_name: str,
    episode_path: str | Path,
    episodes: Iterable[str | Path] | None = None,
    episode_index: int = 0,
    duration_ms: int = 0,
) -> Dict[str, Any]:
    """Return TheIntroDB segments for a local TV episode.

    The return value is always a dict with `segments`; empty means there is
    nothing safe to auto-skip.
    """
    from intro_local_policy import request_identity, current_absence, empty_status
    episode_info = detect_episode_info(show_name, episode_path, episodes, episode_index)
    if not episode_info:
        return {
            "segments": [],
            "reason": "could_not_detect_season_episode",
            "show_name": show_name,
            "episode_path": str(episode_path),
        }

    ids = get_show_ids(show_name)
    if not ids:
        return {
            "segments": [],
            "reason": "could_not_find_show_ids",
            "episode": episode_info,
            "show_name": show_name,
            "episode_path": str(episode_path),
        }

    season = int(episode_info["season"])
    episode = int(episode_info["episode"])
    cache_key = _segment_cache_key(ids, season, episode, duration_ms)
    identity = request_identity(episode_path, show_name, episode_info, cache_key, duration_ms)

    with _CACHE_LOCK:
        cache = _read_json_file(SEGMENT_CACHE_FILE, {})
        cached = cache.get(cache_key) if isinstance(cache, dict) else None
        if isinstance(cached, dict):
            fetched_at = float(cached.get("fetched_at") or 0.0)
            ttl = SEGMENT_CACHE_OK_SECONDS if cached.get("segments") else SEGMENT_CACHE_EMPTY_SECONDS
            if 0 <= _now() - fetched_at < ttl and (
                cached.get("segments") or identity is None or current_absence(cached,identity)
            ):
                return {
                    "negative_evidence": cached.get("negative_evidence"),
                    "reason": cached.get("reason"),
                    "segments": cached.get("segments") if isinstance(cached.get("segments"), list) else [],
                    "cached": True,
                    "cache_key": cache_key,
                    "ids": ids,
                    "episode": episode_info,
                    "source": cached.get("source") or "theintrodb",
                }

    status, body, url = _fetch_theintrodb_segments(ids, season, episode, duration_ms)
    segments: List[Dict[str, Any]] = []
    reason = ""

    if 200 <= status < 300 and isinstance(body, dict):
        segments = _normalize_segment_collection(body)
        reason = "ok" if segments else "no_segments"
    elif status == 404:
        reason = "not_found"
    elif status == 0:
        reason = "no_valid_ids"
    else:
        # Do not cache transient API/rate-limit/network errors as a permanent miss.
        return {
            "segments": [],
            "reason": f"api_error_{status}",
            "status": status,
            "body": body if isinstance(body, dict) else {},
            "url": url,
            "ids": ids,
            "episode": episode_info,
        }

    evidence = None
    if identity is not None and empty_status(status, body, segments) and (
        identity == request_identity(episode_path, show_name, episode_info, cache_key, duration_ms)
    ):
        evidence = {"identity":identity, "status":status}
    with _CACHE_LOCK:
        cache = _read_json_file(SEGMENT_CACHE_FILE, {})
        if not isinstance(cache, dict):
            cache = {}
        cache[cache_key] = {
            "show_name": show_name,
            "episode_path": str(episode_path),
            "ids": ids,
            "episode": episode_info,
            "segments": segments,
            "reason": reason,
            "source": "theintrodb",
            "negative_evidence": evidence,
            "fetched_at": _now(),
        }
        _write_json_file(SEGMENT_CACHE_FILE, cache)

    return {
        "segments": segments,
        "cached": False,
        "cache_key": cache_key,
        "ids": ids,
        "episode": episode_info,
        "reason": reason,
        "negative_evidence": evidence,
        "source": "theintrodb",
    }
