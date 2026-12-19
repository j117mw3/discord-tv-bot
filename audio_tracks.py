"""English audio preference using embedded track metadata, never file-name guesses."""
from __future__ import annotations

import ctypes
import re
from dataclasses import dataclass


class _TrackSpecific(ctypes.Union):
    _fields_ = [("audio", ctypes.c_void_p), ("video", ctypes.c_void_p), ("subtitle", ctypes.c_void_p)]


class _NativeMediaTrack(ctypes.Structure):
    # LibVLC 3's anonymous union occupies ONE pointer, not three consecutive
    # pointers. Some python-vlc releases generate an incorrect MediaTrack layout.
    _fields_ = [("codec", ctypes.c_uint32), ("original_fourcc", ctypes.c_uint32),
                ("id", ctypes.c_int), ("type", ctypes.c_int), ("profile", ctypes.c_int),
                ("level", ctypes.c_int), ("specific", _TrackSpecific),
                ("bitrate", ctypes.c_uint), ("language", ctypes.c_char_p),
                ("description", ctypes.c_char_p)]


def text(value) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")


@dataclass(frozen=True)
class AudioTrack:
    id: int
    language: str = ""
    label: str = ""


def is_english(track: AudioTrack) -> bool:
    language = text(track.language).strip().lower().replace("_", "-")
    if language not in {"", "und", "unknown", "undefined", "mul", "zxx"}:
        return bool(re.match(r"^(?:en|eng|english)(?=$|[^\w])", language))
    return bool(re.search(r"(?<![^\W_])(?:english|eng|en)(?![^\W_])", text(track.label), re.I))


def choose_english(tracks: list[AudioTrack], current_id: int) -> AudioTrack | None:
    candidates = [track for track in tracks if track.id >= 0 and is_english(track)]
    if not candidates:
        return None

    def secondary_audio(track):
        return bool(re.search(r"commentary|audio[\s_-]*description|descriptive|described|visually[\s_-]*impaired|\bAD\b", text(track.label), re.I))

    # Retain VLC's selected English track on ties, avoiding unnecessary audio resets.
    return min(candidates, key=lambda track: (secondary_audio(track), track.id != current_id))


def read_tracks(vlc, media, player, *, subtitles=False) -> list[AudioTrack]:
    """Snapshot LibVLC 3 metadata and release its C allocation on every path.

    python-vlc's tracks_get generator does not release its backing array in the
    deployed binding; use the paired native functions directly instead.
    """
    descriptors = player.video_get_spu_description() if subtitles else player.audio_get_track_description()
    labels = {int(identity): text(label) for identity, label in (descriptors or []) if int(identity) >= 0}
    metadata = {}
    pointer = ctypes.POINTER(vlc.MediaTrack)()
    count = vlc.libvlc_media_tracks_get(media, ctypes.byref(pointer))
    try:
        array = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(_NativeMediaTrack) * count))
        for index in range(count):
            track = array.contents[index].contents
            if track.type == (2 if subtitles else 0):
                metadata[track.id] = (text(track.language), text(track.description))
    finally:
        if pointer:
            vlc.libvlc_media_tracks_release(ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(vlc.MediaTrack))), count)
    # Only live selectable IDs are eligible; do not confuse IDs with list indexes.
    return [AudioTrack(identity, metadata.get(identity, ("", ""))[0],
                       " ".join(filter(None, (metadata.get(identity, ("", ""))[1], label))))
            for identity, label in labels.items()]
