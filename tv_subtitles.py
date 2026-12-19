"""Select available VLC subtitles without reopening the item."""
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from audio_tracks import AudioTrack, is_english, read_tracks


def matching_sidecars(media_path):
    if not media_path:
        return []
    stem = media_path.stem.casefold()
    suffixes = (".srt", ".ass", ".ssa", ".vtt", ".idx")
    matches = []
    try:
        for path in media_path.parent.iterdir():
            suffix = path.suffix.casefold()
            if suffix not in suffixes:
                continue
            subtitle_stem = path.stem.casefold()
            if subtitle_stem == stem:
                priority = 1
            elif subtitle_stem.startswith(stem + "."):
                tag = subtitle_stem[len(stem) + 1:]
                if not re.fullmatch(r"(?:[a-z]{2,3}|english)(?:[-_][a-z0-9]{2,8})*", tag):
                    continue
                priority = 0 if re.split(r"[-_]", tag, maxsplit=1)[0] in {"en", "eng", "english"} else 2
            else:
                continue
            if priority == 0 and path.is_file():
                matches.append((priority, suffixes.index(suffix), path))
    except OSError:
        return []
    return [(priority == 0, path) for priority, _, path in sorted(matches)]


def local_media_path(mrl):
    parsed = urlsplit(mrl)
    if parsed.scheme != "file":
        return None
    authority = f"//{unquote(parsed.netloc)}" if parsed.netloc not in {"", "localhost"} else ""
    return Path(url2pathname(authority + parsed.path))


class Subtitles:
    def __init__(self):
        self.media_key = None
        self.attached = False
        self.pre_attach_ids = set()
        self.sidecar_id = None
        self.pending_sidecar_id = None
        self.attached_path = None
        self.scanned = False
        self.sidecars = []

    def apply(self, vlc, player, enabled, token, local_path=None, youtube_path=None):
        media = player.get_media()
        if media is None:
            return
        try:
            key = (token, media.get_mrl())
            if key != self.media_key:
                self.__init__()
                self.media_key = key
            selected = player.video_get_spu()
            if not enabled:
                if selected >= 0:
                    player.video_set_spu(-1)
                return
            tracks = read_tracks(vlc, media, player, subtitles=True)
            english = next((track.id for track in tracks if track.id >= 0 and is_english(track)), None)
            available = [track.id for track in tracks if track.id >= 0]
            if self.attached:
                if not any(track.id == self.sidecar_id and is_english(
                    AudioTrack(track.id, track.language, "English")
                ) for track in tracks):
                    self.sidecar_id = None
                if selected >= 0 and selected not in self.pre_attach_ids:
                    self.pending_sidecar_id = selected
                if self.sidecar_id is None:
                    added = [track for track in tracks if track.id >= 0 and track.id not in self.pre_attach_ids]
                    # Remember the ID selected by our English attachment even
                    # when ES selection precedes discovery of track metadata.
                    if len(added) == 1 and added[0].id == self.pending_sidecar_id and is_english(
                        AudioTrack(added[0].id, added[0].language, "English")
                    ):
                        self.sidecar_id = added[0].id
            preferred = (self.sidecar_id, english) if youtube_path is not None else (english, self.sidecar_id)
            choice = next((identity for identity in preferred if identity in available), -1)
            if choice != selected:
                player.video_set_spu(choice)
            attach_paths = []
            if not self.attached:
                if youtube_path is not None:
                    attach_paths = [youtube_path]
                elif english is None:
                    if not self.scanned:
                        self.sidecars = matching_sidecars(local_path or local_media_path(key[1]))
                        self.scanned = True
                    attach_paths = [path for tagged, path in self.sidecars if tagged]
            for attach_path in attach_paths:
                self.pre_attach_ids = set(available)
                if player.add_slave(vlc.MediaSlaveType.subtitle, attach_path.resolve().as_uri(), True) == 0:
                    self.attached = True
                    self.attached_path = attach_path
                    attached_id = player.video_get_spu()
                    if attached_id >= 0 and attached_id not in self.pre_attach_ids:
                        self.pending_sidecar_id = attached_id
                    return True if youtube_path is not None else None
            if youtube_path is not None and attach_paths:
                return False
        finally:
            media.release()
