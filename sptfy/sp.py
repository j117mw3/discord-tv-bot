from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

from spotify_scraper import SpotifyClient

log = logging.getLogger("tv_bot")

SPOTIFY_OPEN_TRACK_URL = "https://open.spotify.com/track/{track_id}"


def is_spotify_url(value: str) -> bool:
    if not value:
        return False

    raw = value.strip()
    if raw.lower().startswith("spotify:track:"):
        return True

    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return False

    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]

    return host in {"open.spotify.com", "spotify.link"} or host.endswith(".spotify.com")


def extract_track_id(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        raise ValueError("Spotify URL is empty.")

    if raw.lower().startswith("spotify:track:"):
        track_id = raw.split(":")[-1].strip()
        if track_id:
            return track_id

    parsed = urllib.parse.urlparse(raw)
    parts = [part for part in parsed.path.split("/") if part]

    if len(parts) >= 2 and parts[0].lower() == "track":
        track_id = parts[1].strip()
        if track_id:
            return track_id

    raise ValueError("Only Spotify track links are supported right now. Paste a link like https://open.spotify.com/track/...")


def fetch_track_metadata(track_id: str) -> Dict[str, Any]:
    track_url = f"https://open.spotify.com/track/{track_id}"
    client = SpotifyClient()

    try:
        track = client.get_track_info(track_url)

        artists = []
        for artist in track.get("artists", []):
            if isinstance(artist, dict) and artist.get("name"):
                artists.append(str(artist["name"]))

        album = track.get("album", {})
        images = album.get("images", [])
        image_url = images[0].get("url") if images else ""

        title = str(track.get("name", "Spotify Track")).strip() or "Spotify Track"
        artist_text = ", ".join(artists) if artists else "Spotify"

        return {
            "track_id": track_id,
            "title": title,
            "artists": artist_text,
            "album": str(album.get("name", "")).strip(),
            "duration_ms": int(track.get("duration_ms", 0)),
            "explicit": bool(track.get("explicit", False)),
            "image_url": image_url,
            "open_url": SPOTIFY_OPEN_TRACK_URL.format(track_id=track_id),
            "display_title": f"{title} — {artist_text}" if artist_text else title,
        }
    except Exception as e:
        log.error("SpotifyScraper error: %s", e)
        raise RuntimeError(f"Failed to fetch Spotify track metadata: {e}")
    finally:
        client.close()


def prepare_spotify_track_metadata(url: str) -> Dict[str, Any]:
    track_id = extract_track_id(url)
    return fetch_track_metadata(track_id)


def _find_edge_executable() -> str:
    candidates = [
        shutil.which("msedge"),
        shutil.which("msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
    ]

    for item in candidates:
        if not item:
            continue
        p = Path(item)
        if p.exists() or shutil.which(item):
            return str(p if p.exists() else item)

    raise RuntimeError("Microsoft Edge was not found. Install Edge or add msedge.exe to PATH.")


def _resize_window_corner(hwnd: int) -> None:
    """Resize to 100x30 and move to bottom‑right corner."""
    try:
        import ctypes
        user32 = ctypes.windll.user32

        screen_width = user32.GetSystemMetrics(0)
        screen_height = user32.GetSystemMetrics(1)

        width = 100
        height = 30
        taskbar_margin = 50
        x = screen_width - width - 70
        y = screen_height - height - taskbar_margin
        x = max(0, x)
        y = max(0, y)

        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010

        user32.SetWindowPos(hwnd, None, x, y, width, height, SWP_NOZORDER | SWP_NOACTIVATE)
        log.debug("Resized Edge window to %dx%d at (%d, %d)", width, height, x, y)
    except Exception as e:
        log.warning(f"Could not resize Edge window: {e}")


def _get_process_id_from_hwnd(hwnd: int) -> Optional[int]:
    """Retrieve the process ID that owns the window handle."""
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value if pid.value else None
    except Exception:
        return None


def _terminate_process(pid: int) -> bool:
    """Terminate a process by PID using ctypes, fallback to taskkill."""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        PROCESS_TERMINATE = 0x0001
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if handle:
            result = kernel32.TerminateProcess(handle, 0)
            kernel32.CloseHandle(handle)
            if result:
                log.info(f"Terminated PID {pid} via ctypes")
                return True
    except Exception as e:
        log.warning(f"ctypes termination failed: {e}")

    # Fallback to taskkill
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
        log.info(f"Terminated PID {pid} via taskkill")
        return True
    except Exception as e:
        log.warning(f"taskkill failed: {e}")
    return False


def open_spotify_in_edge_minimized(url: str, auto_close_after_ms: int = 0) -> Dict[str, Any]:
    edge = _find_edge_executable()
    cmd = [edge, "--new-window", f"--app={url}"]

    launcher_proc = None
    actual_pid = None

    try:
        launcher_proc = subprocess.Popen(cmd)
        log.debug(f"Launched Edge with PID {launcher_proc.pid}")

        # Find the window
        hwnd = None
        for _ in range(10):
            time.sleep(0.1)
            try:
                import ctypes
                from ctypes import wintypes

                user32 = ctypes.windll.user32
                EnumWindows = user32.EnumWindows
                GetWindowTextW = user32.GetWindowTextW
                GetWindowTextLengthW = user32.GetWindowTextLengthW
                IsWindowVisible = user32.IsWindowVisible

                def enum_callback(hwnd_candidate, lparam):
                    nonlocal hwnd
                    if not IsWindowVisible(hwnd_candidate):
                        return True
                    length = GetWindowTextLengthW(hwnd_candidate)
                    if length == 0:
                        return True
                    buf = ctypes.create_unicode_buffer(length + 1)
                    GetWindowTextW(hwnd_candidate, buf, length + 1)
                    title = buf.value.lower()
                    if "spotify" in title or "edge" in title:
                        hwnd = hwnd_candidate
                        return False
                    return True

                WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
                enum_func = WNDENUMPROC(enum_callback)
                EnumWindows(enum_func, 0)
            except Exception:
                pass

            if hwnd is not None:
                break

        if hwnd is not None:
            _resize_window_corner(hwnd)
            actual_pid = _get_process_id_from_hwnd(hwnd)
            if actual_pid:
                log.info(f"Captured Edge window PID: {actual_pid}")
            else:
                log.warning("Could not get PID from window handle")
        else:
            log.warning("Could not find Edge window; audio may still play.")

        # Optional auto-close (only if requested, but we'll rely on core's asyncio)
        if auto_close_after_ms > 0:
            def close_later():
                time.sleep(auto_close_after_ms / 1000.0)
                if actual_pid:
                    _terminate_process(actual_pid)
                elif launcher_proc and launcher_proc.poll() is None:
                    launcher_proc.terminate()
                log.info(f"Auto-closed Edge browser after {auto_close_after_ms/1000}s")
            threading.Thread(target=close_later, daemon=True).start()

        return {
            "launcher_proc": launcher_proc,
            "actual_pid": actual_pid
        }
    except Exception as e:
        if launcher_proc and launcher_proc.poll() is None:
            launcher_proc.terminate()
        raise RuntimeError(f"Could not open Spotify in Edge: {e}") from e


def close_spotify_browser(browser_info: Optional[Dict[str, Any]]) -> None:
    if not browser_info:
        return

    launcher_proc = browser_info.get("launcher_proc")
    actual_pid = browser_info.get("actual_pid")

    # Try to kill by actual PID first
    if actual_pid is not None:
        if _terminate_process(actual_pid):
            log.info(f"Closed Spotify browser (PID {actual_pid})")
            return

    # Fallback: kill launcher process and its children
    if launcher_proc and launcher_proc.poll() is None:
        try:
            # Kill the entire process tree
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(launcher_proc.pid)], capture_output=True, check=False)
            log.info(f"Terminated launcher process tree (PID {launcher_proc.pid})")
        except Exception as e:
            log.warning(f"Failed to kill launcher tree: {e}")
            launcher_proc.terminate()
            try:
                launcher_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                launcher_proc.kill()


def prepare_spotify_track(url: str) -> Dict[str, Any]:
    return prepare_spotify_track_metadata(url)
