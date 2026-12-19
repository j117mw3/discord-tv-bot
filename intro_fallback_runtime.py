"""Safe bridge from the offline local index to the existing TV player."""
from pathlib import Path
import math
import os

MIN_CONFIDENCE = 0.90
CACHE_ENV = "TV_INTRO_FINDER_CACHE"


def mode():
    value = os.getenv("TV_INTRO_FINDER_MODE", "report").strip().lower()
    return value if value in {"off", "report", "auto"} else "off"


def _signature(episode):
    stat = Path(episode).stat()
    return (stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino)


def still_current(episode, marker):
    try:
        return marker.get("file_signature") == _signature(episode)
    except (OSError, TypeError, ValueError):
        return False


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _external_types(segments):
    present = set()
    if not isinstance(segments, list):
        return present
    for item in segments:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").strip().lower()
        start, end = item.get("start_ms"), item.get("end_ms")
        if kind not in {"intro", "credits"} or not _number(start) or start < 0:
            continue
        if kind == "credits" and end is None or _number(end) and end > start:
            present.add(kind)
    return present


def _overlaps_external(segments, start_ms, end_ms):
    if not isinstance(segments, list):
        return False
    for item in segments:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "").strip().lower() not in {"intro","recap","credits","preview"}:
            continue
        start, end = item.get("start_ms"), item.get("end_ms")
        if _number(start) and start >= 0 and (
            end is None and str(item.get("type") or "").strip().lower() in {"credits","preview"} and start < end_ms or
            _number(end) and start < end and start < end_ms and start_ms < end
        ):
            return True
    return False


def _alignment(segments, kind, start_ms, end_ms):
    if not isinstance(segments, list):
        return "no_external_marker"
    rules = []
    for m in segments:
        if not isinstance(m, dict) or str(m.get("type") or "").strip().lower() != kind:
            continue
        a,b=m.get("start_ms"),m.get("end_ms")
        if not _number(a) or a < 0:
            continue
        if b is None and kind=="credits":
            rules.append((a,None))
        elif _number(b) and b>a:
            rules.append((a,b))
    if not rules:
        return "no_external_marker"
    for a,b in rules:
        if abs(a-start_ms)<=1500 and b is not None and abs(b-end_ms)<=1500:
            return "aligned_with_external"
    for a,b in rules:
        if b is None and a<end_ms:
            return "external_end_unspecified"
        if b is not None and a<end_ms and start_ms<b:
            return "overlap_different_boundaries"
    return "different_segment_than_external"


def read(episode, duration_ms, segments, enabled, *, report_conflicts=False):
    # Lazy import: a standalone install without detector dependencies still plays normally.
    if duration_ms <= 0:
        return []
    from episode_fallback import load_markers
    path = Path(episode)
    identity = _signature(path)
    cache = Path(os.getenv(CACHE_ENV) or "episode_fallback_cache.json")
    markers = load_markers(cache, path)
    if not isinstance(markers, dict) or identity != _signature(path):
        return []
    hits = []
    official = _external_types(segments)
    for kind in ("intro", "credits"):
        item = markers.get(kind)
        if (kind in official and not report_conflicts) or not enabled(kind) or not isinstance(item, dict):
            continue
        start, end, confidence = (item.get(k) for k in ("start","end","confidence"))
        support = item.get("support")
        if type(support) is not int or support < 2:
            continue
        if not all(_number(v) for v in (start,end,confidence)):
            continue
        if not MIN_CONFIDENCE <= confidence <= 1:
            continue
        start_ms, end_ms = round(start * 1_000), round(end * 1_000)
        if not (0 <= start_ms < end_ms <= duration_ms and end_ms-start_ms >= (8_000 if report_conflicts else 15_000)):
            continue
        if kind == "intro" and (end_ms > min(300_000, duration_ms // 2) or end_ms-start_ms > 150_000):
            continue
        if kind == "credits" and (start_ms < max(duration_ms-240_000, duration_ms//2)):
            continue
        aligned = _alignment(segments, kind, start_ms, end_ms)
        blocked = _overlaps_external(segments,start_ms,end_ms)
        short = end_ms-start_ms < 15_000
        if blocked and not report_conflicts:
            continue
        if aligned == "no_external_marker" and blocked:
            aligned = "overlaps_other_external_marker"
        if aligned == "no_external_marker" and short:
            aligned = "short_audio_range"
        hits.append(dict(type=kind,start_ms=start_ms,end_ms=end_ms,
                         key=f"local:{kind}:{start_ms}:{end_ms}",source="local_audio_fallback",
                         assessment=aligned,
                         recommendation_only=bool(item.get("recommendation_only") or
                             kind=="credits" or kind in official or blocked or short),
                         file_signature=identity))
    return hits


def seek_target(marker, current_ms, length_ms, indexed_length_ms, navigating):
    """Never advance an episode. Leave all material after the inferred range intact."""
    if marker.get("recommendation_only") or mode() != "auto" or navigating or length_ms < 1000 or abs(length_ms-indexed_length_ms)>1000:
        return None
    start,end = marker["start_ms"],marker["end_ms"]
    # Give a user who enters halfway after a manual seek or resumes there control.
    if not start <= current_ms <= start+1000:
        return None
    target = min(end, length_ms - 1000)
    return target if target-current_ms >= 1000 else None
