"""Seekable VLC input for a producer whose stdout can only be read once.

One background reader retains bytes on disk. Each VLC input cursor reads that
same data independently; a backward seek never restarts the producer or media.
"""
from __future__ import annotations

import ctypes
import logging
import tempfile
import threading
import time

log = logging.getLogger("tv_bot")


class RetainedStream:
    def __init__(self, process, prefix=b"", wait_seconds=30.0):
        self.process = process
        self.wait_seconds = wait_seconds
        self._file = tempfile.TemporaryFile(prefix="tv-bot-rewind-")
        self._condition = threading.Condition()
        self._size = 0
        self._done = False
        self._closed = False
        self.error = None
        self._cursors = {}
        self._next_cursor = 0
        self._callbacks = None
        self._prefix = prefix
        self._thread = threading.Thread(target=self._fill, name="YouTubeRetainedData", daemon=True)
        self._thread.start()

    def _fill(self):
        try:
            chunk = self._prefix
            self._prefix = b""
            while True:
                with self._condition:
                    if self._closed:
                        return
                    if chunk:
                        self._file.seek(self._size)
                        self._file.write(chunk)
                        self._file.flush()
                        self._size += len(chunk)
                        self._condition.notify_all()
                chunk = self.process.stdout.read(65536)
                if not chunk:
                    code = self.process.wait()
                    if code:
                        raise OSError(f"YouTube downloader exited with status {code}")
                    break
        except Exception as exc:
            with self._condition:
                if not self._closed:
                    self.error = str(exc)
                    log.warning("[YouTube rewind cache] %s", exc)
        finally:
            with self._condition:
                self._done = True
                self._condition.notify_all()

    def open(self):
        with self._condition:
            if self._closed:
                raise OSError("Video data has been closed")
            self._next_cursor += 1
            self._cursors[self._next_cursor] = 0
            return self._next_cursor, self._size if self._done and not self.error else (2**64 - 1)

    def wait_ready(self, timeout):
        with self._condition:
            ready = self._condition.wait_for(
                lambda: self._size > 0 or self._done or self._closed, timeout
            )
            if not ready or self._size == 0:
                raise OSError(self.error or "YouTube downloader produced no media before timeout")

    def _wait_for(self, offset):
        deadline = time.monotonic() + self.wait_seconds
        while offset > self._size and not self._done and not self._closed:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out buffering YouTube video data")
            self._condition.wait(remaining)
        if self._closed:
            raise OSError("Video data has been closed")
        if offset > self._size:
            raise OSError(self.error or "Seek is beyond the video data")

    def read(self, cursor, length):
        with self._condition:
            offset = self._cursors[cursor]
            deadline = time.monotonic() + self.wait_seconds
            while offset >= self._size and not self._done and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out buffering YouTube video data")
                self._condition.wait(remaining)
            if self._closed:
                raise OSError("Video data has been closed")
            if self.error and offset >= self._size:
                raise OSError(self.error)
            self._file.seek(offset)
            chunk = self._file.read(min(length, self._size - offset))
            self._cursors[cursor] += len(chunk)
            return chunk

    def seek(self, cursor, offset):
        with self._condition:
            # Reject end-relative/overflow probes immediately for unknown sizes.
            if offset < 0 or offset >= 2**63:
                raise OSError("Invalid video byte position")
            self._wait_for(offset)
            self._cursors[cursor] = offset

    def close_cursor(self, cursor):
        with self._condition:
            self._cursors.pop(cursor, None)

    def new_media(self, instance, vlc):
        @vlc.CallbackDecorators.MediaOpenCb
        def opened(opaque, datap, sizep):
            try:
                cursor, size = self.open()
                datap[0], sizep[0] = cursor, size
                return 0
            except Exception:
                return -1

        @vlc.CallbackDecorators.MediaReadCb
        def read(opaque, buffer, length):
            try:
                chunk = self.read(opaque, length)
                ctypes.memmove(buffer, chunk, len(chunk))
                return len(chunk)
            except Exception as exc:
                if not self._closed:
                    self.error = str(exc)
                    log.warning("[YouTube rewind cache] Read failed: %s", exc)
                return -1

        @vlc.CallbackDecorators.MediaSeekCb
        def seek(opaque, offset):
            try:
                self.seek(opaque, offset)
                return 0
            except Exception:
                return -1

        # ctypes callbacks must outlive every native use of the media.
        # Cursor storage belongs to this active video, not a demuxer's temporary
        # input close. Dispose it with the producer when playback is replaced.
        self._callbacks = opened, read, seek
        return instance.media_new_callbacks(opened, read, seek, None, None)

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            self._file.close()

    def join(self, timeout=2.0):
        self._thread.join(timeout)
