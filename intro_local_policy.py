"""Exact external-absence proof and locally indexed skip eligibility."""
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname
import math
import os
import re
import unicodedata
import episode_fallback as ef

KINDS=("intro","recap","credits","preview")


def _title(text):
    return re.sub(r"[^a-z0-9]+","",unicodedata.normalize("NFKD",str(text)).casefold())


def request_identity(episode, show, info, key, duration):
    try:
        filename=ef._episode_key(episode)
        if (not filename or _title(filename[0])!=_title(show)
            or not isinstance(info,dict) or type(duration) is not int or duration<=0
            or (info.get("season"),info.get("episode"))!=filename[1:]
            or not key.endswith(f":s{filename[1]}:e{filename[2]}:d{duration}")
            or not re.match(r"^(?:tmdb|imdb|tvdb):[^:]+:",key)):
            return None
        return {"file":ef._stamp(episode),"episode":list(filename[1:]),"lookup_key":key}
    except (OSError,TypeError,ValueError,AttributeError):
        return None


def empty_status(status, body, segments):
    if segments != [] or type(status) is not int:
        return False
    if status == 404:
        return True
    # Do not trust a proxy's 200 object, malformed segment arrays, or partially
    # decoded metadata. Require the media API's recognizable empty arrays.
    return (200<=status<300 and isinstance(body,dict) and any(k in body for k in KINDS)
            and all(k not in body or body[k]==[] for k in KINDS))


def current_absence(lookup, identity):
    if not isinstance(lookup,dict) or not identity:
        return False
    proof=lookup.get("negative_evidence")
    return (isinstance(proof,dict) and lookup.get("segments")==[]
        and lookup.get("source")=="theintrodb" and proof.get("identity")==identity
        and ((lookup.get("reason")=="not_found" and proof.get("status")==404)
             or (lookup.get("reason")=="no_segments" and type(proof.get("status")) is int
                 and 200<=proof["status"]<300)))


def managed_local(path, roots, mrl):
    try:
        actual=Path(path)
        raw=str(mrl or "")
        parsed=urlsplit(raw)
        if parsed.scheme=="file":
            if parsed.netloc not in {"","localhost"} or parsed.query or parsed.fragment:
                return False
            played=Path(url2pathname(parsed.path))
        elif not parsed.scheme or os.name=="nt" and re.match(r"^[a-zA-Z]:[\\/]",raw):
            played=Path(raw)
        else:
            return False
        actual=ef._local(actual)
        if actual!=ef._local(played) or not actual.is_file():
            return False
        for root in roots:
            try:
                if actual.is_relative_to(ef._local(root)):
                    return True
            except (OSError,ValueError,TypeError):
                continue
        return False
    except (OSError,ValueError,TypeError,RuntimeError):
        return False


def automatic_markers(path, roots, mrl, show, duration, lookup, enabled):
    if not managed_local(path,roots,mrl) or not isinstance(lookup,dict):
        return []
    identity=request_identity(path,show,lookup.get("episode"),lookup.get("cache_key"),duration)
    if not current_absence(lookup,identity):
        return []
    cache=Path(os.getenv("TV_INTRO_FINDER_CACHE") or "episode_fallback_cache.json")
    marks=ef.load_markers(cache,path)
    result=[]
    for kind in ("intro","credits"):
        m=marks.get(kind)
        if (not enabled(kind) or not isinstance(m,dict) or m.get("video_media") is not True
          or type(m.get("support")) is not int or m["support"]<2
          or not .90<=m.get("confidence",0)<=1):
            continue
        reviewed=isinstance(m.get("reviewed"),list) and len(m["reviewed"])==2
        if kind=="credits" and not reviewed:
            continue
        a,b=m["reviewed"] if reviewed else (m.get("start"),m.get("end"))
        if not all(type(v) in (int,float) and math.isfinite(v) for v in (a,b)):
            continue
        if not 0<=a<b or b-a<(8 if kind=="intro" and reviewed else 15):continue
        a,b=round(a*1000),round(b*1000)
        if b>duration:continue
        if kind=="intro" and (b>min(300000,duration//2) or b-a>150000):continue
        if kind=="credits" and a<max(duration-240000,duration//2):continue
        result.append(dict(type=kind,start_ms=a,end_ms=b,key=f"local:{kind}:{a}:{b}",
            source="local_audio_fallback",reviewed=reviewed,absence=identity))
    return result


def still_eligible(path, roots, mrl, marker):
    try:
        return managed_local(path,roots,mrl) and ef._stamp(path)==marker["absence"]["file"]
    except (OSError,ValueError,TypeError,KeyError):
        return False


def seek_target(marker, current, length, looked_up_length, navigating):
    if navigating or length<1000 or abs(length-looked_up_length)>1000:
        return None
    if marker["type"]=="credits" and marker.get("reviewed") is not True:
        return None
    start,end=marker["start_ms"],marker["end_ms"]
    if not start<=current<=start+1000:
        return None
    target=min(end,length-1000)
    return target if target-current>=1000 else None
