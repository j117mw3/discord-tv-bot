"""Persistent TV preferences and per-process volume overrides."""
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Settings:
    english_audio: bool = True
    subtitles: bool = False
    live_chat: bool = False
    comments: bool = False
    chat_layout: str = "slow"
    chat_delay: int = 10
    local_volume: int = 70
    stream_volume: int = 70

    @classmethod
    def load(cls, data, legacy_volume=70):
        if not isinstance(data, dict):
            data = {}
        return cls(
            english_audio=data.get("english_audio", True) is not False,
            subtitles=data.get("subtitles") is True,
            live_chat=data.get("live_chat") is True,
            comments=data.get("comments") is True,
            chat_layout="side" if data.get("chat_layout") == "side" else "slow",
            chat_delay=bounded(data.get("chat_delay"), 120, 10),
            local_volume=bounded(data.get("local_volume"), 100, legacy_volume),
            stream_volume=bounded(data.get("stream_volume"), 200, legacy_volume),
        )

    def updated(self, **changes):
        return replace(self, **changes)


def bounded(value, maximum, default):
    if type(value) is not int:
        value = default
    return max(0, min(maximum, value))
