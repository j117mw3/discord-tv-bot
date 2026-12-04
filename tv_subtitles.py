"""Select available VLC subtitles without reopening the item."""
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from audio_tracks import is_english, read_tracks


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
            if path.is_file():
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
        self.default_id = -1
        self.attached = False
        self.pre_attach_ids = set()
        self.sidecar_id = None
        self.scanned = False
        self.sidecars = []

    def apply(self, vlc, player, enabled, token, local_path=None, youtube_path=None):
        media = player.get_media()
        if media is None:
            return
        try:
            key = (token, media.get_mrl())
            if key != self.media_key:
                self.media_key = key
                self.default_id = -1
                self.attached = False
                self.pre_attach_ids.clear()
                self.sidecar_id = None
                self.scanned = False
                self.sidecars = []
            selected = player.video_get_spu()
            if selected >= 0 and self.default_id < 0 and not self.attached:
                self.default_id = selected
            if not enabled:
                if selected >= 0:
                    player.video_set_spu(-1)
                return
            tracks = read_tracks(vlc, media, player, subtitles=True)
            english = next((track.id for track in tracks if is_english(track)), None)
            available = [track.id for track in tracks]
            if not self.attached and youtube_path is not None:
                if player.add_slave(vlc.MediaSlaveType.subtitle, youtube_path.resolve().as_uri(), True) == 0:
                    self.pre_attach_ids = set(available)
                    self.attached = True
                    return True
                return False
            if english is None and not self.attached:
                if not self.scanned:
                    self.sidecars = matching_sidecars(local_path or local_media_path(key[1]))
                    self.scanned = True
                for is_english_file, path in self.sidecars:
                    if (is_english_file or not tracks) and player.add_slave(
                        vlc.MediaSlaveType.subtitle, path.resolve().as_uri(), True
                    ) == 0:
                        self.pre_attach_ids = set(available)
                        self.attached = True
                        return
            if self.attached and self.sidecar_id not in available:
                added = [track_id for track_id in available if track_id not in self.pre_attach_ids]
                self.sidecar_id = selected if selected in added else next(iter(added), None)
            preferred = (self.sidecar_id, english) if youtube_path is not None else (english, self.sidecar_id)
            choice = next((track_id for track_id in (*preferred, self.default_id, *available)
                           if track_id in available), None)
            if choice is not None and choice != selected:
                player.video_set_spu(choice)
        finally:
            media.release()
