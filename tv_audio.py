"""Runtime controls for the optional Linux VLC stream audio filter."""
import ctypes
import mmap
import os
from pathlib import Path
import sys
import tempfile


class StreamGain:
    def __init__(self):
        self.directory = None
        self.control = None
        self.path = None
        self.available = False
        self.plugin_dir = None
        if not sys.platform.startswith("linux"):
            return
        default = Path(__file__).resolve().parent / "native"
        plugin_dir = Path(os.getenv("GOONFLIX_VLC_PLUGIN_DIR", str(default))).resolve()
        plugin = plugin_dir / "libgoonflix_loudness_plugin.so"
        if not plugin.is_file():
            return
        try:
            ctypes.CDLL(str(plugin))
            self.directory = tempfile.TemporaryDirectory(prefix="goonflix-audio-")
            self.path = Path(self.directory.name) / "gain"
            with self.path.open("w+b") as handle:
                handle.write(bytes((70, 0)))
                handle.flush()
                self.control = mmap.mmap(handle.fileno(), 2)
            self.plugin_dir = plugin_dir
            self.available = True
        except OSError:
            self.close()

    def enable_discovery(self):
        existing = os.environ.get("VLC_PLUGIN_PATH", "").split(os.pathsep)
        path = str(self.plugin_dir)
        if path not in existing:
            os.environ["VLC_PLUGIN_PATH"] = os.pathsep.join([path, *filter(None, existing)])

    def set(self, percent):
        self.control[0] = percent

    @property
    def processing(self):
        return bool(self.control is not None and self.control[1])

    def close(self):
        if self.control is not None:
            self.control.close()
            self.control = None
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None
        self.available = False
