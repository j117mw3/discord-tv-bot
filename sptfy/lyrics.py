"""
Karaoke lyrics module – fetches synced lyrics from LRCLIB and displays them in a full‑screen window.
Audio detection uses VB‑CABLE; visualizer uses Realtime_PyAudio_FFT (Stream_Analyzer).
Rainbow frequency colors and falling bars.
Always opens the window immediately; lyrics and album art load asynchronously.
"""
from __future__ import annotations

import logging
import math
import re
import threading
import queue
import time
import sys
import io
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import tkinter as tk
from PIL import Image, ImageTk
import requests
from bs4 import BeautifulSoup

_current_dir = Path(__file__).parent
if str(_current_dir) not in sys.path:
    sys.path.insert(0, str(_current_dir))

log = logging.getLogger("tv_bot")

# ===== USER ADJUSTABLE OFFSET =====
LYRICS_OFFSET_SECONDS = 0.6
# =================================

# Global buffer (fallback if audio detection unavailable)
_global_buffer_seconds = 5.0

# VB-CABLE audio detection is the Spotify lyric timeline zero point.
# The old reference catch-up path could jump lyrics forward on the first track
# or after skips, so detected audio only gets this tiny latency compensation.
AUDIO_SYNC_BACKDATE_SECONDS = 0.18
# Fallback safety only used if audio detection is unavailable/never detects.
MAX_REFERENCE_CATCHUP_SECONDS = 45.0
# When a user manually skips a Spotify track, VB-CABLE can still contain a tiny
# tail from the old song. For skip-to-next starts, require the input to go quiet
# briefly before accepting the next loud sample as the new song's start.
FRESH_AUDIO_QUIET_SECONDS = 0.35
FRESH_AUDIO_MAX_ARM_WAIT_SECONDS = 2.50
FOCUS_RETRY_MS = (50, 150, 350, 750, 1500, 2500, 4000)

def set_lyrics_buffer(seconds: float) -> None:
    global _global_buffer_seconds
    try:
        value = float(seconds)
    except Exception:
        value = 5.0
    _global_buffer_seconds = max(0.0, value)
    log.info(f"Lyrics fallback buffer set to {_global_buffer_seconds}s")

# ===== DISPLAY TUNING (EDIT THESE) =====
# Lyrics spacing
LYRIC_LINE_SPACING = 130      # vertical distance between main lyric lines
SUBLINE_SPACING = 40          # vertical distance between wrapped sub‑lines
# Font sizes (px)
FONT_SIZES = {
    "center_big": 32,          # currently focused line
    "center_small": 24,        # lines close to center
    "small": 20                # lines further away
}
# Smooth font size transition
FONT_SIZE_STRETCH_DISTANCE = 1.4   # font size changes from 0 to 1.5 lines away (quadratic ease‑out)
# Text wrapping
TEXT_MARGIN_PX = 180           # side margin for lyrics (no cut‑off)
CHAR_WIDTH_FACTOR = 0.6        # accurate for Arial (character width = font_size * factor)
# ===== VISUALIZER GAIN & DYNAMICS =====
VISUALIZER_GAIN = 2.5          # reduced from 4 → more low-end movement
VISUALIZER_MIN_LEVEL = 0.02    # increased from 0.01 → quiet bars disappear sooner
VISUALIZER_POWER = 1.2         # increased from 0.6 → less low‑level boosting, more contrast
# ===== VISUALIZER OPACITY (0.0 = invisible, 1.0 = solid) =====
VISUALIZER_OPACITY = 0.75      # see‑through bars (blend with black background)
# ======================================
VISUALIZER_HEIGHT = 100
VISUALIZER_BAR_COUNT = 60
VISUALIZER_UPDATE_MS = 33
LYRIC_UPDATE_MS = 16
FALLING_DECAY = 0.92
BAR_GLOW_STRENGTH = 0.25
FREQUENCY_COLOR_BOOST = 1.2
VISUALIZER_STIPPLE = None      # set to "gray50" if you want stipple instead of opacity
# ======================================
SCROLL_TRANSITION_SECONDS = 0.75

# Karaoke UI state. All Tkinter objects live on one dedicated Tk thread.
_karaoke_lock = threading.Lock()
_karaoke_request_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
_karaoke_ui_thread: Optional[threading.Thread] = None
_karaoke_ui_root: Optional[tk.Tk] = None
_current_karaoke_window: Optional[tk.Toplevel] = None
_current_karaoke_close_event: Optional[threading.Event] = None
_current_karaoke_audio_monitor: Optional["FFTAudioMonitor"] = None
_current_karaoke_generation = 0
_current_karaoke_update_handler = None
_lyrics_generation = 0


def _next_lyrics_generation() -> int:
    global _lyrics_generation
    with _karaoke_lock:
        _lyrics_generation += 1
        return _lyrics_generation


def _is_latest_lyrics_generation(generation: int) -> bool:
    with _karaoke_lock:
        return generation == _lyrics_generation


def _safe_fire_audio_start_callback(callback: Optional[Callable[[float], None]], started_at_monotonic: float) -> None:
    """Notify core.py that Spotify audio actually started, without letting callback errors break karaoke."""
    if not callable(callback):
        return
    try:
        callback(float(started_at_monotonic))
    except Exception as e:
        log.debug(f"Spotify audio-start callback failed: {e}")


def _start_early_audio_detection(
    generation: int,
    *,
    require_fresh_audio: bool = False,
    on_audio_start: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    """Start Spotify audio detection before the Tk karaoke window is ready.

    The first Spotify track can open Edge and start making sound while Tkinter is
    still spinning up the full-screen lyrics window. If detection starts only
    after the window exists, the code sees already-playing audio and incorrectly
    treats that late moment as 00:00. This early detector starts immediately when
    start_lyrics_display() is called, so the real VB-CABLE detection timestamp is
    preserved even if the UI appears a second or two later.
    """
    event = threading.Event()
    cancel_event = threading.Event()
    state: Dict[str, Any] = {
        "event": event,
        "cancel_event": cancel_event,
        "detected": False,
        "detected_at_monotonic": 0.0,
        "callback_fired": False,
    }

    def run_detector() -> None:
        detected = False
        detected_at = 0.0
        try:
            if generation <= 0 or not _is_latest_lyrics_generation(generation):
                return

            detected = bool(
                _wait_for_audio(
                    timeout=15.0,
                    require_fresh_audio=bool(require_fresh_audio),
                    close_event=cancel_event,
                    generation=generation,
                )
            )
            if detected and _is_latest_lyrics_generation(generation):
                detected_at = time.monotonic()
                state["detected"] = True
                state["detected_at_monotonic"] = detected_at
                _safe_fire_audio_start_callback(on_audio_start, detected_at)
                state["callback_fired"] = True
        except Exception as e:
            log.debug(f"Early Spotify audio detector failed: {e}")
        finally:
            if not detected:
                state["detected"] = False
                state["detected_at_monotonic"] = 0.0
            event.set()

    threading.Thread(target=run_detector, name="KaraokeAudioWaitEarly", daemon=True).start()
    return state


def _ensure_karaoke_ui_thread() -> None:
    global _karaoke_ui_thread
    with _karaoke_lock:
        if _karaoke_ui_thread is not None and _karaoke_ui_thread.is_alive():
            return
        _karaoke_ui_thread = threading.Thread(
            target=_karaoke_ui_loop,
            name="KaraokeTkThread",
            daemon=True,
        )
        _karaoke_ui_thread.start()


def close_current_karaoke(invalidate_pending: bool = True) -> None:
    """
    Ask the dedicated Tk thread to close the current karaoke window.

    invalidate_pending=True also cancels any in-flight lyric/art worker from
    opening a stale Spotify lyrics window after the stream was skipped.
    start_lyrics_display() passes False because it already created the new
    generation for the next Spotify track.
    """
    global _lyrics_generation

    with _karaoke_lock:
        if invalidate_pending:
            _lyrics_generation += 1

        should_signal = (
            (_karaoke_ui_thread is not None and _karaoke_ui_thread.is_alive())
            or _current_karaoke_window is not None
            or _karaoke_ui_root is not None
        )

    if not should_signal:
        return

    _ensure_karaoke_ui_thread()
    _karaoke_request_queue.put({"type": "close"})


def _close_current_karaoke_on_ui_thread() -> None:
    global _current_karaoke_window, _current_karaoke_close_event, _current_karaoke_audio_monitor, _current_karaoke_update_handler, _current_karaoke_generation

    close_event = _current_karaoke_close_event
    if close_event is not None:
        close_event.set()

    monitor = _current_karaoke_audio_monitor
    if monitor is not None:
        try:
            monitor.stop()
        except Exception:
            pass

    window = _current_karaoke_window
    _current_karaoke_window = None
    _current_karaoke_close_event = None
    _current_karaoke_audio_monitor = None
    _current_karaoke_update_handler = None
    _current_karaoke_generation = 0

    if window is not None:
        try:
            if window.winfo_exists():
                window.destroy()
            log.info("Closed karaoke window")
        except Exception as e:
            log.debug(f"Could not destroy karaoke window cleanly: {e}")


def _karaoke_ui_loop() -> None:
    global _karaoke_ui_root, _karaoke_ui_thread

    manager: Optional[tk.Tk] = None
    try:
        manager = tk.Tk()
        manager.withdraw()
        with _karaoke_lock:
            _karaoke_ui_root = manager

        def poll_requests() -> None:
            try:
                while True:
                    request = _karaoke_request_queue.get_nowait()
                    request_type = request.get("type")

                    if request_type == "close":
                        _close_current_karaoke_on_ui_thread()
                        continue

                    if request_type == "update":
                        try:
                            generation = int(request.get("generation", 0))
                        except Exception:
                            generation = 0
                        handler = _current_karaoke_update_handler
                        if (
                            generation > 0
                            and generation == _current_karaoke_generation
                            and _is_latest_lyrics_generation(generation)
                            and callable(handler)
                        ):
                            handler(request)
                        else:
                            log.info("Ignoring stale karaoke update")
                        continue

                    if request_type == "show":
                        try:
                            generation = int(request.get("generation", 0))
                        except Exception:
                            generation = 0

                        if generation <= 0 or not _is_latest_lyrics_generation(generation):
                            log.info("Ignoring stale karaoke request")
                            continue

                        _close_current_karaoke_on_ui_thread()
                        _launch_karaoke_window_on_ui_thread(
                            manager,
                            generation=generation,
                            lyrics=request.get("lyrics") or [],
                            song_duration_sec=float(request.get("song_duration_sec") or 1.0),
                            artist=str(request.get("artist") or "Spotify"),
                            title=str(request.get("title") or "Spotify Track"),
                            background_image_url=request.get("background_image_url"),
                            playback_reference_started_at=request.get("playback_reference_started_at"),
                            lyrics_status=str(request.get("lyrics_status") or "ready"),
                            require_fresh_audio=bool(request.get("require_fresh_audio")),
                            on_audio_start=request.get("on_audio_start"),
                            early_audio_detection=request.get("early_audio_detection"),
                        )
            except queue.Empty:
                pass
            except Exception as e:
                log.error(f"Karaoke UI request error: {e}", exc_info=True)

            try:
                manager.after(50, poll_requests)
            except Exception:
                pass

        manager.after(50, poll_requests)
        manager.mainloop()
    except Exception as e:
        log.error(f"Karaoke UI thread crashed: {e}", exc_info=True)
    finally:
        try:
            _close_current_karaoke_on_ui_thread()
        except Exception:
            pass
        with _karaoke_lock:
            if _karaoke_ui_root is manager:
                _karaoke_ui_root = None
            _karaoke_ui_thread = None


def normalize_lyrics_lines(lyrics: Any) -> List[Dict[str, Any]]:
    if not isinstance(lyrics, list):
        return []

    result: List[Dict[str, Any]] = []
    for line in lyrics:
        if not isinstance(line, dict):
            continue
        try:
            timestamp = float(line.get("timestamp", 0.0))
        except Exception:
            continue
        text = str(line.get("text") or "").strip()
        if text:
            result.append({"timestamp": timestamp, "text": text})

    result.sort(key=lambda item: float(item.get("timestamp", 0.0)))
    return result


def _clean_lyrics_search_piece(value: str) -> str:
    value = str(value or "").strip()
    for bit in (
        "(Official Audio)", "(Official Video)", "[Official Audio]", "[Official Video]",
        "(Audio)", "(Video)", "[Audio]", "[Video]",
    ):
        value = value.replace(bit, "")
    return re.sub(r"\s+", " ", value).strip()


def _parse_lrc_string(lrc_string: str) -> List[Dict[str, Any]]:
    parsed = []
    for line in str(lrc_string or "").splitlines():
        line = line.strip()
        if not line or not line.startswith("["):
            continue

        match = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)", line)
        if match:
            minutes = int(match.group(1))
            seconds = float(match.group(2))
            timestamp = minutes * 60 + seconds
            text = match.group(3).strip()
            if text:
                parsed.append({"timestamp": timestamp, "text": text})
    return normalize_lyrics_lines(parsed)


def fetch_synced_lyrics(artist: str, title: str) -> List[Dict[str, Any]]:
    """Fetch synced lyrics via syncedlyrics/LRCLIB. Returns empty list if none found.

    Tries a few safe query variants because some Spotify metadata returns the
    title as "Song - Artist". That made lyric lookup fail even though the same
    track worked before.
    """
    artist = _clean_lyrics_search_piece(artist)
    title = _clean_lyrics_search_piece(title)
    if not artist or not title:
        log.warning("Missing artist or title, cannot fetch lyrics")
        return []

    clean_title = title
    for sep in (" — ", " – ", " - ", "—", "–"):
        if sep in clean_title:
            left, right = clean_title.rsplit(sep, 1)
            if artist.lower() in right.lower() or right.lower() in artist.lower():
                clean_title = left.strip()
                break

    queries = []
    for query in (
        f"{clean_title} {artist}",
        f"{artist} {clean_title}",
        f"{title} {artist}",
        clean_title,
    ):
        query = _clean_lyrics_search_piece(query)
        if query and query not in queries:
            queries.append(query)

    try:
        import syncedlyrics

        for query in queries:
            log.info(f"Searching synced lyrics for: {query}")
            try:
                lrc_string = syncedlyrics.search(query)
            except Exception as e:
                log.warning(f"Lyrics search failed for '{query}': {e}")
                continue

            if not lrc_string:
                log.info(f"No synced lyrics found for '{query}'")
                continue

            parsed = _parse_lrc_string(lrc_string)
            if parsed:
                log.info(f"Found {len(parsed)} synced lines for '{query}'")
                return parsed

            log.info(f"Lyrics search returned no usable synced lines for '{query}'")

        log.info(f"No synced lyrics found after {len(queries)} query attempt(s) for '{clean_title}' by '{artist}'")
        return []

    except Exception as e:
        log.warning(f"Error fetching/parsing lyrics: {e}")
        return []


def _wait_for_audio(
    device_name: str = "CABLE Output",
    timeout: float = 15.0,
    *,
    require_fresh_audio: bool = False,
    close_event: Optional[threading.Event] = None,
    generation: int = 0,
) -> bool:
    """Wait until audio is detected on the given VB-CABLE device.

    If require_fresh_audio=True, the detector first waits for the input to go
    quiet for a short moment. This prevents a manual skip from syncing the next
    song to the tail of the previous Spotify browser audio.
    """
    try:
        import numpy as np
        import pyaudio

        p = pyaudio.PyAudio()
        device_index = None
        for i in range(p.get_device_count()):
            dev = p.get_device_info_by_index(i)
            if device_name.lower() in dev["name"].lower() and dev["maxInputChannels"] > 0:
                device_index = i
                break

        if device_index is None:
            p.terminate()
            log.warning(f"Could not find audio device '{device_name}', using fallback buffer")
            return False

        stream = p.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=44100,
            input=True,
            input_device_index=device_index,
            frames_per_buffer=1024,
            stream_callback=None,
        )

        start_time = time.time()
        start_mono = time.monotonic()
        threshold = 500
        armed = not require_fresh_audio
        quiet_since: Optional[float] = None
        forced_arm_logged = False
        quiet_arm_logged = False

        if require_fresh_audio:
            log.info(
                "Fresh Spotify audio gate enabled after skip; waiting for old audio tail to clear"
            )

        try:
            while time.time() - start_time < timeout:
                if close_event is not None and close_event.is_set():
                    return False
                if generation and not _is_latest_lyrics_generation(generation):
                    return False

                data = np.frombuffer(stream.read(1024, exception_on_overflow=False), dtype=np.int16)
                level = int(np.max(np.abs(data))) if data.size else 0
                now_mono = time.monotonic()

                if not armed:
                    if level <= threshold:
                        if quiet_since is None:
                            quiet_since = now_mono
                        elif now_mono - quiet_since >= FRESH_AUDIO_QUIET_SECONDS:
                            armed = True
                            if not quiet_arm_logged:
                                quiet_arm_logged = True
                                log.info(
                                    f"Fresh Spotify audio gate armed after {now_mono - start_mono:.2f}s quiet reset"
                                )
                    else:
                        quiet_since = None

                    if (
                        not armed
                        and now_mono - start_mono >= FRESH_AUDIO_MAX_ARM_WAIT_SECONDS
                    ):
                        armed = True
                        if not forced_arm_logged:
                            forced_arm_logged = True
                            log.warning(
                                "Fresh Spotify audio gate timed out waiting for silence; arming anyway"
                            )

                    time.sleep(0.05)
                    continue

                if level > threshold:
                    log.info(f"Audio detected on {device_name} after {time.time() - start_time:.2f}s")
                    return True
                time.sleep(0.05)
        finally:
            stream.close()
            p.terminate()

        log.warning(f"No audio detected on {device_name} within {timeout}s")
        return False

    except ImportError:
        log.warning("pyaudio/numpy not installed – audio detection disabled, using fallback buffer")
        return False
    except Exception as e:
        log.warning(f"Audio detection error: {e}, using fallback buffer")
        return False

class FFTAudioMonitor:
    """
    Uses Stream_Analyzer from src.stream_analyzer to get real‑time FFT data.
    Provides smoothed bar levels and raw FFT for the visualizer.
    """
    def __init__(self, device_name: str = "CABLE Output", bar_count: int = VISUALIZER_BAR_COUNT):
        self.bar_count = bar_count
        self.levels = [0.0] * bar_count
        self.raw_fft = []
        self.running = False
        self.available = False
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._analyzer = None
        self._device_name = device_name

    def start(self) -> bool:
        if self.running:
            return self.available

        self.running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self.running = False
        self._stop_event.set()
        if self._analyzer:
            try:
                self._analyzer.stop()
            except Exception:
                pass

    def get_visualizer_data(self):
        with self._lock:
            return self.levels.copy(), self.raw_fft.copy()

    def _run(self):
        try:
            import numpy as np
            import pyaudio
            from src.stream_analyzer import Stream_Analyzer

            p = pyaudio.PyAudio()
            device_index = None
            for i in range(p.get_device_count()):
                dev = p.get_device_info_by_index(i)
                if self._device_name.lower() in dev["name"].lower() and dev["maxInputChannels"] > 0:
                    device_index = i
                    break
            p.terminate()

            self._analyzer = Stream_Analyzer(
                device=device_index,
                rate=None,
                FFT_window_size_ms=60,
                updates_per_second=500,
                smoothing_length_ms=50,
                n_frequency_bins=self.bar_count,
                visualize=False,
                verbose=False,
                height=VISUALIZER_HEIGHT,
                window_ratio=24/9
            )
            self.available = True
            log.info(f"FFTAudioMonitor started on device '{self._device_name}'")

            peak_floor = 1.0
            epsilon = 1e-6
            while not self._stop_event.is_set():
                _, _, _, binned_fft = self._analyzer.get_audio_features()
                if binned_fft is not None and len(binned_fft) > 0:
                    amplified = np.array(binned_fft) * VISUALIZER_GAIN
                    scaled = np.log1p(amplified * 2.0)

                    current_peak = float(np.max(scaled))
                    peak_floor = max(peak_floor * 0.99, current_peak, 1.0)

                    raw_levels = np.clip(scaled / max(peak_floor, epsilon), 0.0, 1.0)
                    raw_levels[raw_levels < VISUALIZER_MIN_LEVEL] = 0.0
                    levels = np.power(raw_levels, VISUALIZER_POWER).tolist()

                    if len(levels) != self.bar_count:
                        if len(levels) < self.bar_count:
                            levels = levels + [0.0] * (self.bar_count - len(levels))
                        else:
                            levels = levels[:self.bar_count]

                    with self._lock:
                        self.raw_fft = levels
                        smoothed = []
                        for old, new in zip(self.levels, levels):
                            if new > old:
                                smoothed.append(new)
                            else:
                                smoothed.append(max(new, old * 0.85))
                        self.levels = smoothed
                time.sleep(0.033)

        except Exception as e:
            log.error(f"FFTAudioMonitor error: {e}", exc_info=True)
            self.available = False
            self._fallback_animation()

    def _fallback_animation(self):
        import random, math
        while not self._stop_event.is_set():
            now = time.time()
            phase = now * 8.0
            bars = []
            for i in range(self.bar_count):
                t = phase + i * 0.15
                wave = abs(math.sin(t)) * 0.7
                wave += abs(math.sin(t * 2.3)) * 0.2
                wave += abs(math.sin(t * 5.1)) * 0.1
                wave += random.random() * 0.05
                edge = min(i, self.bar_count - i) / (self.bar_count / 2)
                wave *= (edge * 0.6 + 0.4)
                bars.append(min(1.0, wave))
            with self._lock:
                self.raw_fft = bars
                smoothed = []
                for old, new in zip(self.levels, bars):
                    smoothed.append(max(new, old * 0.85))
                self.levels = smoothed
            time.sleep(0.033)


def _force_active_window(root: tk.Tk) -> None:
    try:
        root.update_idletasks()
        root.deiconify()
        root.lift()
        root.focus_force()
        root.attributes("-topmost", True)
        try:
            import ctypes
            hwnd = root.winfo_id()
            ctypes.windll.user32.ShowWindow(hwnd, 9)
            ctypes.windll.user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
    except Exception as e:
        log.debug(f"Could not force karaoke window active: {e}")


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _smoothstep(value: float) -> float:
    value = _clamp(value, 0.0, 1.0)
    return value * value * (3.0 - 2.0 * value)


def _gray(amount: float) -> str:
    value = int(_clamp(amount, 0.0, 255.0))
    return f"#{value:02x}{value:02x}{value:02x}"


def _rainbow_color(freq_ratio: float, intensity: float) -> str:
    hue = (1.0 - freq_ratio)
    if hue < 0.2:
        t = hue / 0.2
        r = 255
        g = int(50 + 150 * t)
        b = 50
    elif hue < 0.4:
        t = (hue - 0.2) / 0.2
        r = 255
        g = int(200 + 55 * t)
        b = int(50 - 30 * t)
    elif hue < 0.6:
        t = (hue - 0.4) / 0.2
        r = int(255 - 155 * t)
        g = 255
        b = int(20 + 30 * t)
    elif hue < 0.8:
        t = (hue - 0.6) / 0.2
        r = int(100 - 80 * t)
        g = int(255 - 55 * t)
        b = int(50 + 180 * t)
    else:
        t = (hue - 0.8) / 0.2
        r = int(20 + 100 * t)
        g = int(200 - 100 * t)
        b = int(230 + 25 * t)

    brightness = 0.4 + intensity * 0.8
    r = int(_clamp(r * brightness, 0, 255))
    g = int(_clamp(g * brightness, 0, 255))
    b = int(_clamp(b * brightness, 0, 255))
    return f"#{r:02x}{g:02x}{b:02x}"


# ---------- Album art extraction from Spotify track URL ----------
def fetch_album_art_from_track_url(track_url: str) -> Optional[str]:
    """
    Extracts the album art image URL from a Spotify track page using Open Graph metadata.
    Returns None if anything fails.
    """
    if not track_url:
        return None

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    try:
        resp = requests.get(track_url, headers=headers, timeout=5)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        og_image = soup.find("meta", property="og:image")
        if og_image and og_image.get("content"):
            return og_image["content"]
        # Fallback: look for a large image with "cover" in the class
        img = soup.find("img", class_=lambda c: c and "cover" in str(c).lower())
        if img and img.get("src"):
            return img["src"]
    except Exception as e:
        log.warning(f"Failed to fetch album art from {track_url}: {e}")
    return None


# ---------- Main karaoke window ----------
def launch_karaoke_window(
    lyrics: List[Dict[str, Any]],
    song_duration_sec: float,
    artist: str,
    title: str,
    background_image_url: Optional[str] = None,
    playback_reference_started_at: Optional[float] = None,
    require_fresh_audio: bool = False,
    on_audio_start: Optional[Callable[[float], None]] = None,
) -> None:
    """Queue a karaoke window to open on the dedicated Tk thread."""
    normalized = normalize_lyrics_lines(lyrics)
    # Always open the window, even if lyrics are empty.

    _ensure_karaoke_ui_thread()
    generation = _next_lyrics_generation()
    early_audio_detection = _start_early_audio_detection(
        generation,
        require_fresh_audio=bool(require_fresh_audio),
        on_audio_start=on_audio_start,
    )
    _karaoke_request_queue.put(
        {
            "type": "show",
            "generation": generation,
            "lyrics": normalized,
            "song_duration_sec": max(1.0, float(song_duration_sec or 1.0)),
            "artist": artist,
            "title": title,
            "background_image_url": background_image_url,
            "playback_reference_started_at": playback_reference_started_at,
            "lyrics_status": "ready" if normalized else "loading",
            "require_fresh_audio": bool(require_fresh_audio),
            "on_audio_start": on_audio_start,
            "early_audio_detection": early_audio_detection,
        }
    )


def _launch_karaoke_window_on_ui_thread(
    manager: tk.Tk,
    generation: int,
    lyrics: List[Dict[str, Any]],
    song_duration_sec: float,
    artist: str,
    title: str,
    background_image_url: Optional[str] = None,
    playback_reference_started_at: Optional[float] = None,
    lyrics_status: str = "ready",
    require_fresh_audio: bool = False,
    on_audio_start: Optional[Callable[[float], None]] = None,
    early_audio_detection: Optional[Dict[str, Any]] = None,
) -> None:
    global _current_karaoke_window, _current_karaoke_close_event, _current_karaoke_audio_monitor, _current_karaoke_generation, _current_karaoke_update_handler

    lyrics = normalize_lyrics_lines(lyrics)
    has_lyrics = len(lyrics) > 0
    timestamps = [float(item["timestamp"]) for item in lyrics] if has_lyrics else []
    lyrics_status = (lyrics_status or ("ready" if has_lyrics else "loading")).strip().lower()

    root = tk.Toplevel(manager)
    close_event = threading.Event()
    audio_ready_event = threading.Event()

    root.title(f"Karaoke – {title} – {artist}")
    root.attributes("-fullscreen", True)
    root.attributes("-topmost", True)
    root.config(bg="black")

    audio_monitor = FFTAudioMonitor(device_name="CABLE Output", bar_count=VISUALIZER_BAR_COUNT)
    _current_karaoke_window = root
    _current_karaoke_close_event = close_event
    _current_karaoke_audio_monitor = audio_monitor
    closing = False

    # Keep a reference to the background image to prevent GC
    bg_img_ref = None

    def close_window() -> None:
        nonlocal closing
        global _current_karaoke_window, _current_karaoke_close_event, _current_karaoke_audio_monitor, _current_karaoke_update_handler, _current_karaoke_generation
        if closing:
            return
        closing = True
        close_event.set()
        if isinstance(early_audio_detection, dict):
            cancel_event = early_audio_detection.get("cancel_event")
            if hasattr(cancel_event, "set"):
                try:
                    cancel_event.set()
                except Exception:
                    pass
        try:
            audio_monitor.stop()
        except Exception:
            pass
        if _current_karaoke_window is root:
            _current_karaoke_window = None
        if _current_karaoke_close_event is close_event:
            _current_karaoke_close_event = None
        if _current_karaoke_audio_monitor is audio_monitor:
            _current_karaoke_audio_monitor = None
        if _current_karaoke_generation == generation:
            _current_karaoke_update_handler = None
            _current_karaoke_generation = 0
        try:
            root.destroy()
        except Exception:
            pass

    def schedule_after(delay_ms: int, callback) -> None:
        if closing:
            return
        try:
            root.after(delay_ms, callback)
        except Exception:
            pass

    root.protocol("WM_DELETE_WINDOW", close_window)

    canvas = tk.Canvas(root, highlightthickness=0, bg="black")
    canvas.pack(fill=tk.BOTH, expand=True)

    # ----- Background album art -----
    if background_image_url:
        try:
            response = requests.get(background_image_url, timeout=5)
            if response.status_code == 200:
                img_data = io.BytesIO(response.content)
                pil_img = Image.open(img_data)
                screen_width = root.winfo_screenwidth()
                screen_height = root.winfo_screenheight()
                img_ratio = pil_img.width / max(1, pil_img.height)
                screen_ratio = screen_width / max(1, screen_height)
                if img_ratio > screen_ratio:
                    new_width = screen_width
                    new_height = int(screen_width / img_ratio)
                else:
                    new_height = screen_height
                    new_width = int(screen_height * img_ratio)
                pil_img = pil_img.resize((new_width, new_height), Image.Resampling.LANCZOS)
                bg_img = ImageTk.PhotoImage(pil_img)
                bg_img_ref = bg_img
                canvas.create_image(screen_width // 2, screen_height // 2, image=bg_img, tags="bg_img")
                # Semi-transparent dark overlay to make lyrics readable (using stipple)
                canvas.create_rectangle(
                    0, 0, screen_width, screen_height,
                    fill="black", stipple="gray50", outline="", tags="bg_overlay",
                )
                log.info("Background album art loaded.")
        except Exception as e:
            log.error(f"Failed to load background image: {e}")

    root._karaoke_bg_img_ref = bg_img_ref

    def apply_karaoke_update(request: Dict[str, Any]) -> None:
        nonlocal lyrics, has_lyrics, timestamps, lyrics_status, last_active_index, bg_img_ref
        if closing or not _is_latest_lyrics_generation(generation):
            return

        if "lyrics_status" in request:
            lyrics_status = str(request.get("lyrics_status") or lyrics_status or "ready").strip().lower()

        if "lyrics" in request:
            updated = normalize_lyrics_lines(request.get("lyrics") or [])
            if updated:
                lyrics = updated
                has_lyrics = True
                timestamps = [float(item["timestamp"]) for item in lyrics]
                lyrics_status = "ready"
                last_active_index = -1
                log.info(f"Karaoke lyrics updated live: {len(lyrics)} synced line(s)")
            elif lyrics_status not in {"loading", "searching"}:
                lyrics = []
                has_lyrics = False
                timestamps = []
                last_active_index = -1

        # If album art arrived after the window opened, hot-swap it in without
        # restarting the lyric timer or audio detector.
        update_art_url = str(request.get("background_image_url") or "").strip()
        if update_art_url and bg_img_ref is None:
            try:
                response = requests.get(update_art_url, timeout=5)
                if response.status_code == 200:
                    img_data = io.BytesIO(response.content)
                    pil_img = Image.open(img_data)
                    screen_width = root.winfo_screenwidth()
                    screen_height = root.winfo_screenheight()
                    img_ratio = pil_img.width / max(1, pil_img.height)
                    screen_ratio = screen_width / max(1, screen_height)
                    if img_ratio > screen_ratio:
                        new_width = screen_width
                        new_height = int(screen_width / img_ratio)
                    else:
                        new_height = screen_height
                        new_width = int(screen_height * img_ratio)
                    pil_img = pil_img.resize((new_width, new_height), Image.Resampling.LANCZOS)
                    bg_img = ImageTk.PhotoImage(pil_img)
                    bg_img_ref = bg_img
                    root._karaoke_bg_img_ref = bg_img_ref
                    canvas.delete("bg_img")
                    canvas.delete("bg_overlay")
                    canvas.create_image(screen_width // 2, screen_height // 2, image=bg_img, tags="bg_img")
                    canvas.create_rectangle(
                        0, 0, screen_width, screen_height,
                        fill="black", stipple="gray50", outline="", tags="bg_overlay",
                    )
                    canvas.tag_lower("bg_img")
                    canvas.tag_raise("bg_overlay", "bg_img")
                    log.info("Background album art loaded live.")
            except Exception as e:
                log.debug(f"Could not hot-swap album art: {e}")

    _current_karaoke_generation = generation
    _current_karaoke_update_handler = apply_karaoke_update

    # ----- Top info label -----
    info_label = tk.Label(
        root,
        text=f"{title}  —  {artist}",
        font=("Arial", 18),
        fg="gray",
        bg="black",
        anchor="e",
    )
    info_label.place(relx=1.0, y=10, anchor="ne", x=-10)

    # ----- Exit button -----
    exit_btn = tk.Button(
        root,
        text="Exit",
        font=("Arial", 14),
        command=close_window,
        bg="red",
        fg="white",
        borderwidth=0,
        padx=8,
        pady=2,
    )
    exit_btn.place(relx=1.0, rely=1.0, anchor="se", x=-20, y=-20)

    _force_active_window(root)
    for _focus_delay in FOCUS_RETRY_MS:
        schedule_after(_focus_delay, lambda r=root: _force_active_window(r))

    # ----- State variables -----
    audio_focus_done = False
    render_loops_started = False
    start_time: Optional[float] = None
    last_active_index = -1
    last_display_position = -1.0
    falling_levels = [0.0] * VISUALIZER_BAR_COUNT
    
    # Cache for wrapped text to avoid recalculating every frame
    wrapped_text_cache: Dict[tuple, List[str]] = {}
    
    # Cache for rainbow colors (visualizer bars)
    rainbow_color_cache: Dict[tuple, str] = {}
    
    # Cache common color strings
    color_cache = {}
    def get_cached_gray(amount: float) -> str:
        key = int(amount)
        if key not in color_cache:
            color_cache[key] = _gray(amount)
        return color_cache[key]
    
    def get_cached_rainbow(freq_ratio: float, intensity: float) -> str:
        cache_key = (round(freq_ratio, 2), round(intensity, 2))
        if cache_key not in rainbow_color_cache:
            rainbow_color_cache[cache_key] = _rainbow_color(freq_ratio, intensity)
        return rainbow_color_cache[cache_key]

    # ----- Helper functions -----
    def split_text_lines(text: str):
        return [ln.strip() for ln in text.split('\n') if ln.strip()]
    
    def wrap_text_for_width(text: str, font_size: int, max_width_px: int) -> List[str]:
        """
        Wrap text to fit within max_width_px.
        Splits extra‑long words character‑by‑character.
        """
        cache_key = (text, font_size, max_width_px)
        if cache_key in wrapped_text_cache:
            return wrapped_text_cache[cache_key]
        
        avg_char_width = font_size * CHAR_WIDTH_FACTOR
        max_chars_per_line = max(1, int(max_width_px / avg_char_width))
        
        if len(text) <= max_chars_per_line:
            wrapped_text_cache[cache_key] = [text]
            return [text]
        
        words = text.split()
        lines = []
        current_line = []
        current_length = 0
        
        for word in words:
            if len(word) > max_chars_per_line:
                if current_line:
                    lines.append(' '.join(current_line))
                    current_line = []
                    current_length = 0
                for start in range(0, len(word), max_chars_per_line):
                    chunk = word[start:start + max_chars_per_line]
                    lines.append(chunk)
                continue
            
            space_len = 1 if current_line else 0
            if current_length + space_len + len(word) <= max_chars_per_line:
                current_line.append(word)
                current_length += space_len + len(word)
            else:
                lines.append(' '.join(current_line))
                current_line = [word]
                current_length = len(word)
        
        if current_line:
            lines.append(' '.join(current_line))
        
        result = lines if lines else [text]
        wrapped_text_cache[cache_key] = result
        return result

    def get_display_position(elapsed: float) -> float:
        if not has_lyrics:
            return 0.0
        active_index = 0
        while active_index + 1 < len(timestamps) and elapsed >= timestamps[active_index + 1]:
            active_index += 1
        if active_index + 1 >= len(timestamps):
            return float(active_index)
        next_timestamp = timestamps[active_index + 1]
        current_timestamp = timestamps[active_index]
        transition_start = max(current_timestamp, next_timestamp - SCROLL_TRANSITION_SECONDS)
        if elapsed < transition_start:
            return float(active_index)
        transition_length = max(0.001, next_timestamp - transition_start)
        progress = _smoothstep((elapsed - transition_start) / transition_length)
        return float(active_index) + progress

    # ----- Draw visualizer (semi‑transparent rainbow bars with opacity) -----
    def draw_visualizer():
        nonlocal falling_levels
        if closing:
            return
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())

        canvas.delete("viz_bars")

        levels, _ = audio_monitor.get_visualizer_data()
        if not levels:
            levels = [0.0] * VISUALIZER_BAR_COUNT

        bar_count = len(levels)
        gap = 2
        bar_width = max(2, (width - gap * (bar_count + 1)) / max(1, bar_count))
        base_y = height - 18
        max_bar_height = VISUALIZER_HEIGHT - 22

        # Update falling levels
        for i in range(bar_count):
            if levels[i] > falling_levels[i]:
                falling_levels[i] = levels[i]
            else:
                falling_levels[i] *= FALLING_DECAY
                if falling_levels[i] < 0.01:
                    falling_levels[i] = 0.0

        for i, level in enumerate(levels):
            level = _clamp(level, 0.0, 1.0)
            freq_ratio = i / max(1, bar_count - 1)
            color_strength = level ** 0.7
            bar_color = get_cached_rainbow(freq_ratio, color_strength)

            # ----- Apply opacity (blend with black) -----
            opacity = _clamp(VISUALIZER_OPACITY, 0.0, 1.0)
            if opacity < 1.0:
                r = int(bar_color[1:3], 16)
                g = int(bar_color[3:5], 16)
                b = int(bar_color[5:7], 16)
                r = int(r * opacity)
                g = int(g * opacity)
                b = int(b * opacity)
                bar_color = f"#{r:02x}{g:02x}{b:02x}"

            x1 = gap + i * (bar_width + gap)
            x2 = x1 + bar_width
            bar_height = max(2.0, level * max_bar_height)
            y1 = base_y - bar_height
            y2 = base_y

            # Glow effect (semi‑transparent, with same opacity)
            glow_width = bar_width * (1 + BAR_GLOW_STRENGTH * level)
            glow_x1 = x1 - (glow_width - bar_width) / 2
            glow_x2 = x2 + (glow_width - bar_width) / 2
            glow_height = bar_height * (1 + BAR_GLOW_STRENGTH * level)
            glow_y1 = base_y - glow_height
            # Glow uses lower opacity
            glow_opacity = max(0.0, min(1.0, opacity * 0.4))
            glow_color = bar_color
            if glow_opacity < 1.0:
                # Use black background mixing: (glow_color * glow_opacity)
                r = int(bar_color[1:3], 16)
                g = int(bar_color[3:5], 16)
                b = int(bar_color[5:7], 16)
                r = int(r * glow_opacity)
                g = int(g * glow_opacity)
                b = int(b * glow_opacity)
                glow_color = f"#{r:02x}{g:02x}{b:02x}"
            canvas.create_rectangle(
                glow_x1, glow_y1, glow_x2, y2,
                fill=glow_color,
                outline="", tags="viz_bars"
            )

            # Main bar: optionally with stipple (if enabled) but now mostly opacity
            if VISUALIZER_STIPPLE:
                canvas.create_rectangle(
                    x1, y1, x2, y2,
                    fill=bar_color, stipple=VISUALIZER_STIPPLE, outline="", tags="viz_bars"
                )
            else:
                canvas.create_rectangle(
                    x1, y1, x2, y2,
                    fill=bar_color, outline="", tags="viz_bars"
                )

            # Falling peak indicator (solid, not faded)
            fall_height = falling_levels[i] * max_bar_height
            if fall_height > bar_height + 2:
                fall_y1 = base_y - fall_height
                canvas.create_rectangle(
                    x1, fall_y1, x2, fall_y1 + 2,
                    fill=get_cached_rainbow(freq_ratio, 1.0),
                    outline="", tags="viz_bars"
                )

        schedule_after(VISUALIZER_UPDATE_MS, draw_visualizer)

    # ----- Draw lyrics (smooth font size, no vertical bounce) -----
    def draw_lyrics():
        nonlocal last_active_index
        if closing:
            return
        if start_time is None:
            schedule_after(LYRIC_UPDATE_MS, draw_lyrics)
            return

        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        center_x = width // 2
        center_y = int(height * 0.48)
        visualizer_top = height - VISUALIZER_HEIGHT - 20

        elapsed = time.time() - start_time + LYRICS_OFFSET_SECONDS
        canvas.delete("lyrics")

        if not has_lyrics:
            status = str(lyrics_status or "ready").strip().lower()
            if status in {"loading", "searching"}:
                message = "Searching synced lyrics..."
            elif status == "error":
                message = "♪ Could not load synced lyrics ♪"
            else:
                message = "♪ No synced lyrics for this track ♪"
            canvas.create_text(
                center_x, center_y,
                text=message,
                font=("Arial", 36, "italic"),
                fill="#eeeeee",
                justify="center",
                tags="lyrics"
            )
            if elapsed < song_duration_sec + 0.5:
                schedule_after(LYRIC_UPDATE_MS, draw_lyrics)
            else:
                schedule_after(1000, close_window)
            return

        display_position = get_display_position(elapsed)
        active_index = int(round(display_position))
        active_index = max(0, min(active_index, len(lyrics) - 1))

        if active_index != last_active_index:
            last_active_index = active_index
            log.debug(f"Lyrics line {active_index + 1}/{len(lyrics)}")

        # Show previous, current and next line (distance up to 2.0)
        indices_to_show = {active_index}
        if active_index + 1 < len(lyrics):
            indices_to_show.add(active_index + 1)
        if active_index - 1 >= 0:
            indices_to_show.add(active_index - 1)

        max_font_size = FONT_SIZES["center_big"]
        min_font_size = FONT_SIZES["small"]

        for idx in indices_to_show:
            offset = idx - display_position
            distance = abs(offset)
            if distance > 2.0:
                continue

            # Font size: quadratic ease‑out (t = t*t) stretched
            t = _clamp(distance / FONT_SIZE_STRETCH_DISTANCE, 0.0, 1.0)
            t = t * t   # ease‑out
            font_size = max_font_size - (max_font_size - min_font_size) * t
            font_size = max(min_font_size, min(max_font_size, font_size))

            # Brightness: interpolate between 255 (center) and 180 (far)
            brightness = 255 - 75 * t
            brightness = _clamp(brightness, 120, 255)

            # Font weight: bold for larger sizes (>= 28)
            weight = "bold" if font_size >= 28 else "normal"
            font_tuple = ("Arial", int(round(font_size)), weight)

            # Base Y coordinate (no vertical centering)
            base_y = center_y + offset * LYRIC_LINE_SPACING

            if base_y + 40 < 0 or base_y - 40 > height:
                continue

            line = lyrics[idx].get("text", "").strip() or "♪ ... ♪"
            sublines = split_text_lines(line)
            if not sublines:
                sublines = ["♪"]

            # Wrap each subline with side margin
            max_text_width = width - TEXT_MARGIN_PX
            wrapped_sublines = []
            for subline in sublines:
                wrapped = wrap_text_for_width(subline, int(round(font_size)), max_text_width)
                wrapped_sublines.extend(wrapped)

            # First subline exactly at base_y; others go downward
            y = base_y
            for sub_idx, sub in enumerate(wrapped_sublines):
                fill_color = get_cached_gray(brightness * (0.9 if sub_idx > 0 else 1.0))
                canvas.create_text(
                    center_x, y,
                    text=sub,
                    font=font_tuple,
                    fill=fill_color,
                    justify="center",
                    tags="lyrics"
                )
                y += SUBLINE_SPACING

        if elapsed < song_duration_sec + 0.5:
            schedule_after(LYRIC_UPDATE_MS, draw_lyrics)
        else:
            schedule_after(1000, close_window)

    # ----- Poll thread signals (audio detection, close) -----
    def poll_thread_signals() -> None:
        nonlocal audio_focus_done, render_loops_started
        if closing:
            return
        if close_event.is_set():
            close_window()
            return
        if audio_ready_event.is_set() and not render_loops_started:
            render_loops_started = True
            audio_focus_done = True
            try:
                audio_monitor.start()
            except Exception as e:
                log.warning(f"Could not start audio visualizer monitor: {e}")
            canvas.delete("startup_status")
            _force_active_window(root)
            draw_lyrics()
            draw_visualizer()
        elif audio_ready_event.is_set() and not audio_focus_done:
            audio_focus_done = True
            _force_active_window(root)
        schedule_after(50, poll_thread_signals)

    # ----- Wait for audio and start lyrics timer -----
    def wait_for_audio_and_sync():
        nonlocal start_time
        if close_event.is_set() or not _is_latest_lyrics_generation(generation):
            return

        try:
            reference = float(playback_reference_started_at or 0.0)
        except Exception:
            reference = 0.0

        detected = False
        detected_at_monotonic = 0.0
        used_early_detector = False

        if isinstance(early_audio_detection, dict):
            early_event = early_audio_detection.get("event")
            if hasattr(early_event, "wait"):
                used_early_detector = True
                early_event.wait(timeout=15.5)
                detected = bool(early_audio_detection.get("detected"))
                try:
                    detected_at_monotonic = float(early_audio_detection.get("detected_at_monotonic") or 0.0)
                except Exception:
                    detected_at_monotonic = 0.0

        if not used_early_detector:
            detected = bool(
                _wait_for_audio(
                    timeout=15.0,
                    require_fresh_audio=bool(require_fresh_audio),
                    close_event=close_event,
                    generation=generation,
                )
            )
            detected_at_monotonic = time.monotonic() if detected else 0.0

        if close_event.is_set() or not _is_latest_lyrics_generation(generation):
            return

        if detected and detected_at_monotonic <= 0.0:
            detected_at_monotonic = time.monotonic()

        # This value is ONLY for the Discord panel/auto-stop callback.
        # Keep it as the raw VB-CABLE detection time. Do not subtract lyric catch-up.
        panel_audio_started_at_monotonic = detected_at_monotonic

        if detected:
            # Treat the fresh VB-CABLE detection as 00:00 for the lyric timeline.
            # Do not calculate a large catch-up from playback_reference_started_at;
            # the reference can be several seconds early on the first unprefetched
            # Spotify track, which made lyrics appear and then jump forward.
            catchup_seconds = max(0.0, float(AUDIO_SYNC_BACKDATE_SECONDS or 0.0))
            detection_age = max(0.0, time.monotonic() - detected_at_monotonic)
            start_time = time.time() - detection_age - catchup_seconds
            log.info(
                f"Lyrics sync started on audio detection "
                f"(age={detection_age:.2f}s, backdate={catchup_seconds:.2f}s, offset={LYRICS_OFFSET_SECONDS}s)"
            )
        else:
            if reference > 0.0:
                target_monotonic = reference + float(_global_buffer_seconds)
                remaining = max(0.0, target_monotonic - time.monotonic())
                if remaining > 0.0:
                    log.info(
                        f"No audio detected yet; waiting {remaining:.2f}s until fallback start "
                        f"based on browser launch reference (offset={LYRICS_OFFSET_SECONDS}s)"
                    )
                    time.sleep(remaining)
                if close_event.is_set() or not _is_latest_lyrics_generation(generation):
                    return
                late_catchup = max(0.0, time.monotonic() - target_monotonic)
                start_time = time.time() - min(late_catchup, MAX_REFERENCE_CATCHUP_SECONDS)
                panel_audio_started_at_monotonic = time.monotonic()
            else:
                log.info(f"No audio detected, using fallback buffer of {_global_buffer_seconds}s (offset={LYRICS_OFFSET_SECONDS}s)")
                time.sleep(_global_buffer_seconds)
                if close_event.is_set() or not _is_latest_lyrics_generation(generation):
                    return
                start_time = time.time()
                panel_audio_started_at_monotonic = time.monotonic()

        callback_already_fired = bool(
            isinstance(early_audio_detection, dict)
            and early_audio_detection.get("callback_fired")
        )
        if not callback_already_fired:
            _safe_fire_audio_start_callback(on_audio_start, panel_audio_started_at_monotonic)
            if isinstance(early_audio_detection, dict):
                early_audio_detection["callback_fired"] = True
        audio_ready_event.set()

    threading.Thread(target=wait_for_audio_and_sync, name="KaraokeAudioWait", daemon=True).start()

    # Show loading message while waiting for audio
    width = max(1, root.winfo_screenwidth())
    height = max(1, root.winfo_screenheight())
    canvas.create_text(
        width // 2,
        height // 2,
        text="Waiting for Spotify audio...",
        font=("Arial", 30, "bold"),
        fill="#bbbbbb",
        tags="startup_status",
    )

    auto_close_delay = int((song_duration_sec + 20.0) * 1000)
    schedule_after(50, poll_thread_signals)
    schedule_after(auto_close_delay, close_window)


def start_lyrics_display(
    artist: str,
    title: str,
    duration_ms: int,
    track_url: Optional[str] = None,
    prefetched_lyrics: Optional[List[Dict[str, Any]]] = None,
    prefetched_album_art_url: Optional[str] = None,
    lyrics_prefetched: bool = False,
    playback_reference_started_at: Optional[float] = None,
    require_fresh_audio: bool = False,
    on_audio_start: Optional[Callable[[float], None]] = None,
) -> None:
    """
    Starts the karaoke window without touching Tkinter from this caller thread.

    Important behavior for Spotify:
    - The window opens immediately, before slow lyric/art network calls finish.
    - Missing lyrics are fetched in the background and pushed into the already-open window.
    - Audio sync starts from VB-CABLE detection. The browser/reference time is only
      used as a fallback if audio detection is unavailable.
    """
    generation = _next_lyrics_generation()
    close_current_karaoke(invalidate_pending=False)
    early_audio_detection = _start_early_audio_detection(
        generation,
        require_fresh_audio=bool(require_fresh_audio),
        on_audio_start=on_audio_start,
    )

    initial_lyrics = normalize_lyrics_lines(prefetched_lyrics)
    initial_art_url = str(prefetched_album_art_url or "").strip() or None
    initial_status = "ready" if initial_lyrics else ("none" if lyrics_prefetched else "loading")

    _ensure_karaoke_ui_thread()
    _karaoke_request_queue.put(
        {
            "type": "show",
            "generation": generation,
            "lyrics": initial_lyrics,
            "song_duration_sec": max(1.0, duration_ms / 1000.0),
            "artist": artist,
            "title": title,
            "background_image_url": initial_art_url,
            "playback_reference_started_at": playback_reference_started_at,
            "lyrics_status": initial_status,
            "require_fresh_audio": bool(require_fresh_audio),
            "on_audio_start": on_audio_start,
            "early_audio_detection": early_audio_detection,
        }
    )

    def _worker() -> None:
        lyrics = initial_lyrics
        lyrics_status = "ready" if lyrics else "none"

        if not lyrics:
            if lyrics_prefetched:
                log.info(f"Prefetched lyrics were empty for {title}; skipping duplicate live lyrics fetch")
                lyrics_status = "none"
            else:
                log.info(f"Lyrics were not prefetched for {title}; fetching live lyrics")
                try:
                    lyrics = normalize_lyrics_lines(fetch_synced_lyrics(artist, title))
                    lyrics_status = "ready" if lyrics else "none"
                except Exception as e:
                    log.warning(f"Live lyrics fetch failed for {title}: {e}")
                    lyrics = []
                    lyrics_status = "error"

        if not _is_latest_lyrics_generation(generation):
            return

        album_art_url = initial_art_url
        if album_art_url:
            log.info("Using prefetched Spotify album art.")
        elif track_url:
            album_art_url = fetch_album_art_from_track_url(track_url)
            if album_art_url:
                log.info("Album art fetched from Spotify track page.")
            else:
                log.warning("Could not fetch album art, continuing with black background.")

        if not _is_latest_lyrics_generation(generation):
            return

        _karaoke_request_queue.put(
            {
                "type": "update",
                "generation": generation,
                "lyrics": lyrics,
                "lyrics_status": lyrics_status,
                "background_image_url": album_art_url,
            }
        )

    # Spawn the worker only when lyrics or album art still need background work.
    if (not initial_lyrics and not lyrics_prefetched) or not initial_art_url:
        threading.Thread(target=_worker, name="KaraokeLyricsFetch", daemon=True).start()