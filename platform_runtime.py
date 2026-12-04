from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

OS_NAME = platform.system().strip().lower()
IS_WINDOWS = OS_NAME == "windows"
IS_LINUX = OS_NAME == "linux"

SPOTIFY_BROWSER_LABEL = "Firefox" if IS_LINUX else "Edge"


def get_default_shows_path() -> str:
    """Return the TV library path for this OS, with env override support.

    Windows keeps the original C:\\Shows default. Linux defaults to ~/Videos.
    Set TV_SHOWS_PATH or TV_SHOWS_DIR to override on either OS.
    """
    override = os.getenv("TV_SHOWS_PATH") or os.getenv("TV_SHOWS_DIR")
    if override:
        return str(Path(override).expanduser())

    if IS_WINDOWS:
        return r"C:\Shows"

    return str(Path.home() / "Videos")


def _run_quiet(cmd: list[str], timeout: float = 2.5) -> bool:
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        return True
    except Exception:
        return False


def bring_vlc_to_front(player: Any, log: Optional[Any] = None) -> bool:
    """Best-effort VLC focus helper for Windows and Linux.

    Windows uses the existing HWND behavior. Linux uses wmctrl/xdotool when the
    desktop session allows it. Wayland may block external window activation, so
    this intentionally fails silently and lets VLC fullscreen continue anyway.
    """
    if player is None:
        return False

    if IS_WINDOWS:
        try:
            import ctypes

            hwnd = None
            try:
                hwnd = player.get_hwnd()
            except Exception:
                hwnd = None
            if not hwnd:
                return False

            hwnd = int(hwnd)
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32

            SW_RESTORE = 9
            HWND_TOPMOST = -1
            HWND_NOTOPMOST = -2
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_SHOWWINDOW = 0x0040

            fg_hwnd = user32.GetForegroundWindow()
            current_thread_id = kernel32.GetCurrentThreadId()
            fg_thread_id = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            target_thread_id = user32.GetWindowThreadProcessId(hwnd, None)

            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)

            attached_fg = False
            attached_target = False
            if fg_thread_id and fg_thread_id != current_thread_id:
                attached_fg = bool(user32.AttachThreadInput(current_thread_id, fg_thread_id, True))
            if target_thread_id and target_thread_id != current_thread_id:
                attached_target = bool(user32.AttachThreadInput(current_thread_id, target_thread_id, True))

            user32.BringWindowToTop(hwnd)
            ok = bool(user32.SetForegroundWindow(hwnd))
            user32.SetFocus(hwnd)
            user32.SetActiveWindow(hwnd)

            if attached_fg:
                user32.AttachThreadInput(current_thread_id, fg_thread_id, False)
            if attached_target:
                user32.AttachThreadInput(current_thread_id, target_thread_id, False)

            return ok or bool(user32.GetForegroundWindow() == hwnd)
        except Exception as e:
            if log is not None:
                try:
                    log.warning("Could not bring VLC to front on Windows: %s", e)
                except Exception:
                    pass
            return False

    if IS_LINUX:
        # Try VLC's X11 window id first. This is not always available because VLC
        # can create its own video window when python-vlc is not embedded.
        xwindow = None
        try:
            getter = getattr(player, "get_xwindow", None)
            if callable(getter):
                value = getter()
                if value:
                    xwindow = str(int(value))
        except Exception:
            xwindow = None

        if xwindow and shutil.which("xdotool"):
            if _run_quiet(["xdotool", "windowactivate", "--sync", xwindow]):
                return True

        # Fallback: activate any visible VLC window by class/title. Works on X11.
        if shutil.which("wmctrl"):
            for target in ("vlc.Vlc", "VLC media player", "VLC"):
                if _run_quiet(["wmctrl", "-x", "-a", target]) or _run_quiet(["wmctrl", "-a", target]):
                    return True

        if shutil.which("xdotool"):
            for args in (
                ["xdotool", "search", "--onlyvisible", "--class", "vlc", "windowactivate", "%@"],
                ["xdotool", "search", "--onlyvisible", "--name", "VLC", "windowactivate", "%@"],
            ):
                if _run_quiet(args):
                    return True

    return False
