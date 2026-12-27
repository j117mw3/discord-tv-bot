from __future__ import annotations
from bot_env import setting

import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

OS_NAME = platform.system().strip().lower()
IS_WINDOWS = OS_NAME == "windows"
IS_LINUX = OS_NAME == "linux"

SPOTIFY_BROWSER_LABEL = "Firefox" if IS_LINUX else "Edge"


LIBRARIES_FILE = "libraries.json"
LIBRARIES_ENV_VARS = ("TV_SHOWS_PATHS", "TV_SHOWS_DIRS", "TV_LIBRARY_PATHS")
LIBRARIES_FILE_ENV_VARS = ("TV_LIBRARIES_FILE", "TV_LIBRARY_CONFIG")


def _is_falsey_config_value(value: Any) -> bool:
    if isinstance(value, bool):
        return not value
    if value is None:
        return False
    text = str(value).strip().lower()
    return text in {"0", "false", "no", "off", "disabled"}


def _is_truthy_config_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    text = str(value).strip().lower()
    return text in {"1", "true", "yes", "on", "enabled", "mount", "mounted", "network"}


def library_requires_mount(library: Dict[str, Any]) -> bool:
    """Return True when a library root should only count while mounted.

    This is meant for SMB/NAS/network-drive mount points such as /media/example.
    If the Windows PC/NAS is turned off, the mount disappears or becomes
    inaccessible, and the library watcher can remove those shows from the bot.
    """
    if not isinstance(library, dict):
        return False
    return any(
        _is_truthy_config_value(library.get(key))
        for key in ("require_mount", "must_be_mounted", "network", "network_drive")
    )




def _clean_config_url(value: Any) -> str:
    raw = str(value or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    # Keep this intentionally simple: VLC/rclone users may use a CDN, reverse
    # proxy, or normal web server. The bot only needs a clean base URL.
    if not raw.endswith("/"):
        raw += "/"
    return raw


def library_playback_url_base(library: Dict[str, Any]) -> str:
    """Return an optional public/CDN playback URL base for a library root.

    This lets a mounted cloud library be scanned through its local mount path
    while VLC plays the matching public URL. Example:
        path: /media/example
        playback_url_base: https://storage.example.com/Shows/

    If no value is configured, the bot plays files by their local/mounted path.
    Several aliases are accepted so public configs can be easy to understand.
    """
    if not isinstance(library, dict):
        return ""

    playback = library.get("playback")
    if isinstance(playback, dict):
        for key in (
            "url_base",
            "playback_url_base",
            "public_url_base",
            "domain_url",
            "domain_url_base",
            "cdn_url_base",
        ):
            value = _clean_config_url(playback.get(key))
            if value:
                return value

    for key in (
        "playback_url_base",
        "public_url_base",
        "url_base",
        "domain_url",
        "domain_url_base",
        "cdn_url_base",
    ):
        value = _clean_config_url(library.get(key))
        if value:
            return value

    return ""

def _clean_config_path(value: Any) -> str:
    raw = str(value or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    return str(Path(raw).expanduser())


def _path_key(path: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.path.expanduser(path)))
    except Exception:
        return str(path or "").strip().lower()


def _library_name_from_path(path: str, fallback_index: int = 1) -> str:
    try:
        name = Path(path).expanduser().name
    except Exception:
        name = ""
    return name or f"Library {fallback_index}"


def _dedupe_libraries(libraries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: set[str] = set()
    result: List[Dict[str, Any]] = []
    for library in libraries:
        path = str(library.get("path") or "").strip()
        if not path:
            continue
        key = _path_key(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(library)
    return result


def _libraries_from_env_path_list(value: str, source: str) -> List[Dict[str, Any]]:
    libraries: List[Dict[str, Any]] = []
    for idx, raw_path in enumerate(str(value or "").split(os.pathsep), start=1):
        path = _clean_config_path(raw_path)
        if not path:
            continue
        libraries.append(
            {
                "name": _library_name_from_path(path, idx),
                "path": path,
                "source": source,
            }
        )
    return _dedupe_libraries(libraries)


def _library_config_candidates() -> List[Path]:
    candidates: List[Path] = []

    for env_name in LIBRARIES_FILE_ENV_VARS:
        value = os.getenv(env_name, "").strip()
        if value:
            candidates.append(Path(value).expanduser())

    cwd = Path.cwd()
    module_dir = Path(__file__).resolve().parent
    candidates.append(cwd / LIBRARIES_FILE)
    candidates.append(module_dir / LIBRARIES_FILE)

    seen: set[str] = set()
    ordered: List[Path] = []
    for candidate in candidates:
        try:
            key = str(candidate.resolve())
        except Exception:
            key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(candidate)
    return ordered


def _libraries_from_json_file() -> List[Dict[str, Any]]:
    try:
        import json
    except Exception:
        return []

    config_path: Optional[Path] = None
    for candidate in _library_config_candidates():
        try:
            if candidate.is_file():
                config_path = candidate
                break
        except Exception:
            continue

    if config_path is None:
        return []

    try:
        with open(config_path, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for entry in raw.get("libraries", []):
                if isinstance(entry, dict):
                    for field in ("path", "playback_url_base"):
                        value = entry.get(field)
                        if isinstance(value, str) and value.startswith("$" + "{TV_LIBRARY_") and value.endswith("}"):
                            entry[field] = setting(value[2:-1])
    except Exception:
        return []

    entries: Any = raw
    if isinstance(raw, dict):
        for key in ("libraries", "show_libraries", "paths", "roots"):
            value = raw.get(key)
            if isinstance(value, list):
                entries = value
                break
        else:
            entries = []

    if not isinstance(entries, list):
        return []

    libraries: List[Dict[str, Any]] = []
    for idx, entry in enumerate(entries, start=1):
        playback_url_base = ""

        if isinstance(entry, str):
            path = _clean_config_path(entry)
            name = _library_name_from_path(path, idx)
            enabled = True
            require_mount = False
        elif isinstance(entry, dict):
            if _is_falsey_config_value(entry.get("enabled", True)):
                continue
            path = _clean_config_path(
                entry.get("path")
                or entry.get("root")
                or entry.get("shows_path")
                or entry.get("folder")
            )
            name = str(entry.get("name") or entry.get("label") or "").strip()
            if not name:
                name = _library_name_from_path(path, idx)
            enabled = True
            require_mount = library_requires_mount(entry)
            playback_url_base = library_playback_url_base(entry)
        else:
            continue

        if not enabled or not path:
            continue

        library: Dict[str, Any] = {
            "name": name[:100],
            "path": path,
            "source": str(config_path),
        }
        if require_mount:
            library["require_mount"] = True
        if playback_url_base:
            library["playback_url_base"] = playback_url_base
        libraries.append(library)

    return _dedupe_libraries(libraries)


def get_tv_library_roots() -> List[Dict[str, Any]]:
    """Return enabled TV library roots in priority order.

    Priority:
    1. TV_SHOWS_PATHS / TV_SHOWS_DIRS / TV_LIBRARY_PATHS env var, using the
       OS path-list separator (; on Windows, : on Linux).
    2. libraries.json in the current folder or beside this file.
    3. Existing single-root TV_SHOWS_PATH / TV_SHOWS_DIR behavior.
    4. OS default (C:\\Shows on Windows, ~/Videos on Linux).

    Each library root is a dict with name, path, and source. The paths can be
    local folders or already-mounted network shares such as /media/example.
    Optional playback_url_base lets a mounted/cloud library browse locally but
    play through a public/CDN URL.
    """
    for env_name in LIBRARIES_ENV_VARS:
        value = os.getenv(env_name, "").strip()
        if value:
            libraries = _libraries_from_env_path_list(value, env_name)
            if libraries:
                return libraries

    libraries = _libraries_from_json_file()
    if libraries:
        return libraries

    default_path = get_default_shows_path()
    return [
        {
            "name": _library_name_from_path(default_path, 1),
            "path": default_path,
            "source": "default",
        }
    ]


def format_library_roots_for_log(libraries: List[Dict[str, Any]]) -> str:
    parts: List[str] = []
    for library in libraries:
        name = str(library.get("name") or "Library").strip() or "Library"
        path = str(library.get("path") or "").strip()
        if path:
            playback_url_base = library_playback_url_base(library)
            suffix = " → URL playback" if playback_url_base else ""
            parts.append(f"{name}: {path}{suffix}")
    return "; ".join(parts)


def get_default_shows_path() -> str:
    """Return the TV library path for this OS, with env override support.

    Windows keeps the original C:\\Shows default. Linux defaults to ~/Videos.
    Set TV_SHOWS_PATH or TV_SHOWS_DIR to override on either OS.
    """
    override = os.getenv("TV_SHOWS_PATH") or os.getenv("TV_SHOWS_DIR")
    if override:
        return str(Path(override).expanduser())

    if IS_WINDOWS:
        return setting("TV_WINDOWS_SHOWS_PATH")

    return str(Path.home() / setting("TV_DEFAULT_SHOWS_FOLDER"))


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
