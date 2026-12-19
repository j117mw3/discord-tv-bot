"""Offline evidence for recurring episode audio (not semantic credits detection)."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import unicodedata
import stat
import subprocess
import tempfile
import time
from pathlib import Path

VERSION = 3
RATE, HOP, FRAME = 4000, 1000, 2000
HEAD, TAIL = 300.0, 240.0
MAX_PEERS, MAX_RECORDS, MAX_CACHE = 4, 512, 2_000_000
FORMATS = {".mp4": "mov", ".mkv": "matroska", ".avi": "avi",
           ".mov": "mov", ".m4v": "mov", ".webm": "matroska"}

def _local(path):
    path = Path(path)
    if str(path).startswith(("//", "\\\\")):
        raise ValueError("network path not accepted")
    resolved = path.resolve(strict=True)
    if str(resolved).startswith(("//", "\\\\")):
        raise ValueError("network path not accepted")
    return resolved

def _stamp(path):
    path = _local(path)
    s = path.stat()
    if not stat.S_ISREG(s.st_mode) or path.suffix.lower() not in FORMATS or s.st_size <= 0:
        raise ValueError("unsupported local media")
    return [str(path), s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_dev, s.st_ino]

def _cache_read(path):
    try:
        with Path(path).open("rb") as f:
            data = json.loads(f.read(MAX_CACHE + 1))
        if not isinstance(data, dict) or data.get("version") != VERSION:
            return {}
        records = data.get("records")
        return records if isinstance(records, dict) and len(records) <= MAX_RECORDS else {}
    except (OSError, ValueError, TypeError, RecursionError):
        return {}

def load_markers(cache_path, media_path):
    """Return current cached evidence only. No decode, scan, import of NumPy or writes."""
    try:
        target = _stamp(media_path)
        record = _cache_read(cache_path).get(target[0])
        if not isinstance(record, dict) or record.get("file") != target:
            return {}
        duration = record.get("duration")
        if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
            return {}
        result = {}
        for kind, mark in record.get("markers", {}).items():
            if kind not in {"intro", "credits"} or not isinstance(mark, dict):
                continue
            start, end, confidence = (mark[k] for k in ("start", "end", "confidence"))
            if not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end, confidence)):
                continue
            if not (0 <= start < end <= duration and 8 <= end - start <= 120 and 0 <= confidence <= 1):
                continue
            if kind == "intro" and end > min(HEAD, duration * .35):
                continue
            if kind == "credits" and start < max(duration - TAIL, duration * .65):
                continue
            supports = mark["peers"]
            if not isinstance(supports, list) or not 2 <= len(supports) <= MAX_PEERS:
                continue
            ids = set()
            for p in supports:
                if not isinstance(p, list) or len(p) != len(target):
                    continue
                peer = _stamp(p[0])
                if p == peer and peer[0] != target[0] and tuple(peer[-2:]) != tuple(target[-2:]):
                    ids.add(tuple(peer[-2:]))
            if len(ids) >= 2:
                result[kind] = {"start": start, "end": end, "confidence": confidence,
                                "support": len(ids), "evidence": "recurring-local-audio",
                                "recommendation_only": kind == "credits",
                                "video_media": record.get("video_media") is True}
                approved = record.get(kind+"_review")
                if isinstance(approved, dict):
                    a,b = approved.get("start"),approved.get("end")
                    if all(type(x) in (int,float) and math.isfinite(x) for x in (a,b)) and (
                        start <= a < b <= end and b-a>=(8 if kind=="intro" else 15) and record.get("video_media") is True
                    ):
                        result[kind]["reviewed"] = [a,b]
        return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return {}

def _run(args, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("index time budget exhausted")
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=True, timeout=min(18, left)).stdout

def _probe(path, ffprobe, deadline):
    raw = _run([ffprobe, "-v", "error", "-protocol_whitelist", "file",
                "-f", FORMATS[Path(path).suffix.lower()], "-show_entries", "format=duration", "-of", "csv=p=0", path], deadline)
    dur = float(raw.strip())
    if not math.isfinite(dur) or not 75 <= dur <= 6 * 3600:
        raise ValueError("duration outside episode limits")
    return dur

def _has_video(path, ffprobe, deadline):
    raw = _run([ffprobe,"-v","error","-protocol_whitelist","file","-f",FORMATS[Path(path).suffix.lower()],
                "-select_streams","V:0","-show_entries","stream=codec_type","-of","csv=p=0",path],deadline)
    return any(line.strip()==b"video" for line in raw.splitlines())

def _features(path, start, length, ffmpeg, deadline, np):
    raw = _run([ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                "-ss", f"{start:.6f}", "-threads", "1", "-f", FORMATS[Path(path).suffix.lower()], "-i", path,
                "-map", "0:a:0", "-vn", "-sn", "-dn", "-t", f"{length:.6f}",
                "-threads", "1", "-ac", "1", "-ar", str(RATE),
                "-f", "s16le", "pipe:1"], deadline)
    # -t caps decoded output; reject short/truncated reads instead of inventing timestamps.
    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
    if len(x) < (length - 1.5) * RATE:
        raise ValueError("incomplete audio window")
    x = x[:round(length * RATE)]
    frames = np.lib.stride_tricks.sliding_window_view(x, FRAME)[::HOP]
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    power = abs(np.fft.rfft(frames * np.hanning(FRAME))) ** 2
    edges = np.unique(np.geomspace(44, 1900, 30).astype(int) * FRAME // RATE)
    bands = np.stack([np.log(np.mean(power[:, a:b], axis=1) + 1e-6)
                      for a, b in zip(edges[:-1], edges[1:])], axis=1)
    stationary = np.std(bands[1:] - bands[:-1], axis=1)
    prev = np.concatenate((bands[:1], bands[:-1]), axis=0)
    # Shape plus temporal change; centering rejects global loudness differences.
    delta = bands - prev
    feat = np.concatenate((bands - bands.mean(axis=1, keepdims=True),
                           (delta - delta.mean(axis=1, keepdims=True)) * 1.7), axis=1)
    feat /= np.maximum(np.linalg.norm(feat, axis=1, keepdims=True), 1e-8)
    good = (rms > .004) & (np.r_[0, stationary] > .18)
    return feat.astype(np.float32), good, hashlib.sha256(raw).hexdigest()

def _runs(score, np):
    # Allow a one-frame dropout but never turn sparse hits into a contiguous segment.
    ok = score >= .89
    if len(ok) > 2:
        ok[1:-1] |= ok[:-2] & ok[2:]
    cuts = np.flatnonzero(np.diff(np.r_[False, ok, False]))
    return [(int(a), int(b), float(score[a:b].mean()))
            for a, b in zip(cuts[::2], cuts[1::2])
            if b - a >= 36 and float(score[a:b].mean()) >= .91]

def _match(a, b, np):
    va, ga, _ = a
    vb, gb, _ = b
    matrix = va @ vb.T
    # A little silence inside an otherwise dynamic segment is tolerated, but
    # silence may not masquerade as shared audio. Poor frames count as zero.
    matrix[~ga, :] = 0
    matrix[:, ~gb] = 0
    matches = []
    min_size = 36
    for offset in range(-len(va) + min_size, len(vb) - min_size + 1):
        diag = matrix.diagonal(offset)
        for s, e, q in _runs(diag, np):
            a0, b0 = s + max(0, -offset), s + max(0, offset)
            if e - s > .76 * min(len(va), len(vb)):
                return (), True  # same cut or window-wide background: cannot vote
            if e - s <= 480:
                matches.append((a0, a0 + e - s, b0, q))
    if not matches:
        return (), False
    matches.sort(key=lambda x: ((x[1]-x[0])*x[3], x[3]), reverse=True)
    best = matches[0]
    for alt in matches[1:]:
        # Adjacent offsets on the same occurrence are not separate evidence.
        offset_gap = abs((best[2] - best[0]) - (alt[2] - alt[0]))
        if (offset_gap >= 8 or abs(best[0] - alt[0]) >= 8) and (
                (alt[1]-alt[0])*alt[3] >= .78*(best[1]-best[0])*best[3]):
            return (), False
    return best, False

def _consensus(votes, start):
    if len(votes) < 2:
        return None
    groups = []
    for a, b, q, p in votes:
        group = [(x,y,z,peer) for x,y,z,peer in votes if abs(a-x) <= 4 and abs(b-y) <= 4]
        if len(group) >= 2:
            groups.append(group)
    if not groups:
        return None
    best = max(groups, key=len)
    if any(len(g) == len(best) and set(x[3][0] for x in g) != set(x[3][0] for x in best)
           for g in groups):
        return None
    left = start + max(x[0] for x in best) * HOP / RATE
    right = start + min(x[1] for x in best) * HOP / RATE
    if not 8 <= right - left <= 120:
        return None
    return {"start": round(left, 3), "end": round(right, 3),
            "confidence": round(min(x[2] for x in best), 4),
            "peers": [x[3] for x in best]}

def _save(cache_path, key, record):
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    temp = None
    try:
        records = _cache_read(path)
        records.pop(key, None)
        records[key] = record
        while len(records) > MAX_RECORDS:
            records.pop(next(iter(records)))
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                         dir=path.parent, prefix=".episode-fallback-") as f:
            temp = f.name
            json.dump({"version": VERSION, "records": records}, f, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        if os.path.getsize(temp) > MAX_CACHE:
            raise ValueError("episode audio cache exceeds size bound")
        os.replace(temp, path)
    finally:
        if temp and os.path.isfile(temp):
            os.unlink(temp)
        os.close(fd)
        lock.unlink(missing_ok=True)

_EPISODE = re.compile(r"(?<![A-Za-z0-9])S(\d{1,2})E(\d{1,3})(?!\d)", re.I)
_MULTI = re.compile(r"^\s*(?:[-_.+ ]\s*)?(?:E(?:P)?\s*\d|S\d+E\d|[-+]\s*\d)", re.I)
MAX_SIBLING_ENTRIES = 1024
MAX_EPISODE_DISTANCE = 6

def _episode_key(path):
    name = unicodedata.normalize("NFKC", Path(path).stem)
    matches = list(_EPISODE.finditer(name))
    if len(matches) != 1:
        return None
    m = matches[0]
    prefix = re.sub(r"[. _-]+", " ", name[:m.start()].casefold()).strip()
    if not prefix or _MULTI.search(name[m.end():]):
        return None
    return prefix, int(m.group(1)), int(m.group(2))

def select_peers(media_path, media_root):
    """Bounded and conservative: same folder, parsed show/season, one cut per episode."""
    root = _local(media_root)
    target = _local(media_path)
    if not target.is_relative_to(root):
        raise ValueError("target outside allowed root")
    key = _episode_key(target)
    if key is None:
        raise ValueError("automatic peers need a single numbered episode filename")
    by_episode = {}
    for idx, sibling in enumerate(target.parent.iterdir()):
        if idx >= MAX_SIBLING_ENTRIES:
            raise ValueError("too many sibling entries; use explicit peers")
        if sibling.suffix.lower() not in FORMATS or not sibling.is_file():
            continue
        other = _episode_key(sibling)
        if other is None or other[:2] != key[:2]:
            continue
        if not 1 <= abs(key[2] - other[2]) <= MAX_EPISODE_DISTANCE:
            continue
        resolved = _local(sibling)
        if resolved.parent != target.parent or not resolved.is_relative_to(root):
            continue
        by_episode.setdefault(other[2], []).append(resolved)
    ranked = sorted((n, paths[0]) for n,paths in by_episode.items() if len(paths)==1)
    # Prefer equally close later episodes; a special/pilot is still allowed
    # to vote, but cannot prevent two independently matching siblings.
    ranked.sort(key=lambda r:(abs(r[0]-key[2]), r[0] < key[2], r[0]))
    return [p for _,p in ranked[:MAX_PEERS]]

def index_episode(media_path, peers, cache_path, *, media_root, ffmpeg="ffmpeg", ffprobe="ffprobe", diagnostics=None):
    """Offline only. Operator supplies sibling episodes from the same season/cut/audio track."""
    import numpy as np
    root = _local(media_root)
    if not root.is_dir():
        raise ValueError("media root must be a directory")
    target = _stamp(media_path)
    target_path = Path(target[0])
    if not target_path.is_relative_to(root):
        raise ValueError("target outside allowed root")
    auto = peers is None
    peers = select_peers(target_path, root) if auto else list(peers)
    if diagnostics is not None:
        diagnostics.update(selection="automatic" if auto else "explicit", planned_peers=len(peers), markers={})
    if auto and len(peers) < 2:
        if diagnostics is not None: diagnostics["result"] = "insufficient_unambiguous_siblings"
        return {}
    if not 2 <= len(peers) <= MAX_PEERS:
        raise ValueError("supply two to four independent sibling episodes")
    refs = []
    ids = {tuple(target[-2:])}
    target_num = _episode_key(target_path)
    numbered = {target_num} if target_num else set()
    for path in peers:
        ref = _stamp(path)
        resolved = Path(ref[0])
        if not resolved.is_relative_to(root) or resolved.parent != target_path.parent:
            raise ValueError("peer outside target season folder")
        ref_num = _episode_key(resolved)
        if target_num and ref_num and target_num[:2] != ref_num[:2]:
            raise ValueError("explicit peer has a different numbered show or season")
        if ref_num and ref_num in numbered:
            continue
        if ref_num:
            numbered.add(ref_num)
        ident = tuple(ref[-2:])
        if ref[0] == target[0] or ident in ids:
            continue
        ids.add(ident)
        refs.append(ref)
    if len(refs) < 2:
        if diagnostics is not None: diagnostics["result"] = "insufficient_independent_files"
        return {}
    deadline = time.monotonic() + 100
    durations = [_probe(p[0], ffprobe, deadline) for p in [target, *refs]]
    markers = {}
    for kind in ("intro", "credits"):
        starts = [0.0 if kind == "intro" else max(d - TAIL, d * .65) for d in durations]
        lengths = [min(HEAD, d * .35) if kind == "intro" else d - s
                   for d, s in zip(durations, starts)]
        extracted = [_features(p[0], s, n, ffmpeg, deadline, np)
                     for p, s, n in zip([target, *refs], starts, lengths)]
        votes, accepted = [], [extracted[0]]
        for ref, x in zip(refs, extracted[1:]):
            if time.monotonic() > deadline:
                raise TimeoutError("index time budget exhausted")
            # Byte-identical decoded windows and window-wide audio matches cannot
            # increase support (e.g. duplicate episode in another container).
            if any(x[2] == prior[2] or _match(prior, x, np)[1] for prior in accepted):
                continue
            match, unsafe = _match(extracted[0], x, np)
            if not unsafe:
                accepted.append(x)
            if match and not unsafe:
                a, b, _, confidence = match
                votes.append((a, b, confidence, ref))
        consensus = _consensus(votes, starts[0])
        if consensus:
            markers[kind] = consensus
        if diagnostics is not None:
            diagnostics["markers"][kind] = {"pair_votes":len(votes), "support":len(consensus["peers"]) if consensus else 0,
                "result":"agreed" if consensus else "insufficient_pair_votes" if len(votes)<2 else "disagree_or_ambiguous"}
    if any(_stamp(p[0]) != p for p in [target, *refs]):
        raise ValueError("media changed during indexing")
    playable_video = _has_video(target[0],ffprobe,deadline) if markers else False
    if _stamp(target_path)!=target:
        raise ValueError("media changed during indexing")
    _save(cache_path, target[0], {"file": target, "duration": durations[0], "markers": markers,
                                 "video_media":playable_video})
    return load_markers(cache_path, media_path)

def approve_range(cache_path, media_path, media_root, start, end, kind):
    """Operator records reviewed boundaries without changing the underlying detector range."""
    if kind not in {"intro","credits"}:raise ValueError("unsupported review marker")
    minimum=8 if kind=="intro" else 15
    target=_stamp(media_path)
    if not Path(target[0]).is_relative_to(_local(media_root)):
        raise ValueError("target outside allowed root")
    record=_cache_read(cache_path).get(target[0])
    mark=load_markers(cache_path,media_path).get(kind,{})
    if not isinstance(record,dict) or not mark.get("video_media") or mark.get("confidence",0)<.90:
        raise ValueError("index an actual video with a supported audio candidate before approving")
    if not all(type(x) in (int,float) and math.isfinite(x) for x in (start,end)) or not (
       mark["start"]<=start<end<=mark["end"] and end-start>=minimum
    ):
        raise ValueError(f"approval must be a reviewed interval of at least {minimum} seconds inside the candidate")
    if _stamp(media_path)!=target or record.get("file")!=target:
        raise ValueError("video revision changed; reindex")
    record[kind+"_review"]={"start":start,"end":end}
    _save(cache_path,target[0],record)
    return load_markers(cache_path,media_path)

def approve_credits(cache_path, media_path, media_root, start, end):
    return approve_range(cache_path,media_path,media_root,start,end,"credits")

def main():
    p = argparse.ArgumentParser(description="Offline recurring episode audio candidates")
    p.add_argument("--root", required=True, help="Local media root")
    p.add_argument("--cache", required=True, help="Bot-local private cache JSON")
    p.add_argument("episode")
    p.add_argument("peers", nargs="*", help="Omit to select nearby numbered siblings")
    p.add_argument("--diagnostics", action="store_true")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--approve-intro", nargs=2, type=float, metavar=("START","END"),
                   help="Approve a reviewed intro range, including short title sequences")
    g.add_argument("--approve-credits", nargs=2, type=float, metavar=("START","END"),
                   help="Approve a verified credits-only range in seconds; console review required")
    args = p.parse_args()
    try:
        diag = {} if args.diagnostics else None
        if args.approve_credits or args.approve_intro:
            if args.peers:
                raise ValueError("credits approval does not accept peer arguments")
            marks = approve_range(args.cache,args.episode,args.root,*(args.approve_credits or args.approve_intro),
                                  "credits" if args.approve_credits else "intro")
        else:
            marks = index_episode(args.episode, args.peers or None, args.cache, media_root=args.root, diagnostics=diag)
    except (ImportError, subprocess.SubprocessError, OSError, ValueError, TimeoutError) as error:
        p.exit(2, f"No markers indexed ({type(error).__name__}); check local files, NumPy and FFmpeg/FFprobe.\n")
    print(json.dumps(marks if diag is None else {"markers":marks,"diagnostics":diag}, indent=2))

if __name__ == "__main__":
    main()
