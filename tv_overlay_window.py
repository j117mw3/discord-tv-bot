"""One X11 overlay window drawn on the desktop that OBS already captures."""
from __future__ import annotations

import ctypes
from ctypes.util import find_library
import json
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk


def command(*args):
    try:
        return subprocess.check_output(args, timeout=0.7, text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""


def vlc_window(pid):
    for line in command("wmctrl", "-l", "-p", "-G", "-x").splitlines():
        parts = line.split(maxsplit=9)
        # VLC 3's standalone XCB window sets WM_CLASS and its title, but
        # it may omit _NET_WM_PID. The per-process title is set by LibVLC.
        if len(parts) == 10 and parts[9] == f"Goonflix VLC {pid}":
            try:
                return parts[0], tuple(map(int, parts[3:7]))
            except ValueError:
                continue
    return None, None


def flags(window):
    return command("xprop", "-id", window, "_NET_WM_STATE")


def change_flags(window, action, value):
    command("wmctrl", "-i", "-r", window, "-b", f"{action},{value}")


def move(window, rect):
    command("wmctrl", "-i", "-r", window, "-e", "0," + ",".join(map(str, rect)))


def monitor_for(root, window_rect):
    monitors = []
    for line in command("xrandr", "--listactivemonitors").splitlines():
        match = re.search(r"(\d+)/\d+x(\d+)/\d+([+-]\d+)([+-]\d+)", line)
        if match:
            w, h, x, y = map(int, match.groups())
            monitors.append((x, y, w, h))
    if window_rect:
        x, y, w, h = window_rect
        for monitor in monitors:
            sx, sy, sw, sh = monitor
            if sx <= x + w / 2 < sx + sw and sy <= y + h / 2 < sy + sh:
                return monitor
    return monitors[0] if monitors else (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())


def make_clickthrough(root):
    xlib_name, xext_name = find_library("X11"), find_library("Xext")
    if not xlib_name or not xext_name:
        raise RuntimeError("X11 input shaping is unavailable")
    xlib, xext = ctypes.CDLL(xlib_name), ctypes.CDLL(xext_name)
    display_t, xid = ctypes.c_void_p, ctypes.c_ulong
    xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    xlib.XOpenDisplay.restype = display_t
    xlib.XCloseDisplay.argtypes = [display_t]
    xlib.XFree.argtypes = [ctypes.c_void_p]
    xlib.XQueryTree.argtypes = [display_t, xid, ctypes.POINTER(xid), ctypes.POINTER(xid),
                               ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
    xext.XShapeCombineRectangles.argtypes = [
        display_t, xid, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ]
    display = xlib.XOpenDisplay(None)
    if not display:
        raise RuntimeError("Could not open the X11 display")
    try:
        native = root.winfo_id()
        root_id, parent = xid(), xid()
        descendants, count = ctypes.c_void_p(), ctypes.c_uint()
        has_tree = xlib.XQueryTree(display, native, ctypes.byref(root_id), ctypes.byref(parent),
                                   ctypes.byref(descendants), ctypes.byref(count))
        if descendants:
            xlib.XFree(descendants)
        # ShapeInput=2 and ShapeSet=0. Tk may wrap the client in a separate X window.
        xext.XShapeCombineRectangles(display, native, 2, 0, 0, None, 0, 0, 0)
        if has_tree and parent.value not in {0, root_id.value}:
            xext.XShapeCombineRectangles(display, parent, 2, 0, 0, None, 0, 0, 0)
    finally:
        xlib.XCloseDisplay(display)


class Window:
    def __init__(self, pid):
        self.pid = pid
        self.root = tk.Tk(className="GoonflixOverlay")
        self.root.withdraw()
        self.root.overrideredirect(True)
        self.root.wm_attributes("-topmost", True)
        self.root.configure(bg="#161a22")
        self.inbox = queue.Queue()
        self.frame = {}
        self.dock = None
        self.dimensions = None
        self.dimensions_at = 0.0
        self.shaped = False
        self.render_key = None
        self.playback = None
        threading.Thread(target=self._receive, daemon=True).start()

    def _receive(self):
        try:
            for line in sys.stdin:
                self.inbox.put(json.loads(line))
        finally:
            self.inbox.put(None)

    def restore(self):
        if not self.dock:
            return
        window, rect, state = self.dock
        self.dock = None
        move(window, rect)
        if "_NET_WM_STATE_MAXIMIZED_VERT" in state:
            change_flags(window, "add", "maximized_vert")
        if "_NET_WM_STATE_MAXIMIZED_HORZ" in state:
            change_flags(window, "add", "maximized_horz")
        if "_NET_WM_STATE_FULLSCREEN" in state:
            change_flags(window, "add", "fullscreen")

    def poll(self):
        try:
            while True:
                self.frame = self.inbox.get_nowait()
                if self.frame is None:
                    self.root.quit()
                    return
                playback = self.frame.get("playback")
                if self.playback != playback:
                    self.restore()
                    self.playback = playback
                    self.dimensions = None
        except queue.Empty:
            pass
        try:
            self.render(self.frame)
        except (OSError, RuntimeError, tk.TclError) as error:
            print(f"Goonflix overlay could not draw: {error}", file=sys.stderr)
            self.root.quit()
            return
        self.root.after(120, self.poll)

    def render(self, frame):
        if not frame:
            self.root.withdraw()
            self.restore()
            self.render_key = None
            return
        now = time.monotonic()
        if self.dimensions is None or now - self.dimensions_at > 1.5:
            window, rect = vlc_window(self.pid)
            self.dimensions = (window, rect, monitor_for(self.root, rect))
            self.dimensions_at = now
        window, rect, (x, y, width, height) = self.dimensions
        if not window:
            self.root.withdraw()
            self.restore()
            self.render_key = None
            return
        margin = max(14, round(width * 0.013))
        side = bool(frame.get("side"))
        panel_width = max(200, round(width * 0.24))
        panel_height = height if side else round(height * 0.26)
        if self.dock and (not side or self.dock[0] != window):
            self.restore()
        desired_width = width - panel_width - 16
        first_dock = self.dock is None
        if side and (first_dock or rect[2] > desired_width + 40):
            state = flags(window)
            if first_dock:
                self.dock = (window, rect, state)
            if first_dock or "_NET_WM_STATE_FULLSCREEN" in state:
                change_flags(window, "remove", "fullscreen,maximized_vert")
                change_flags(window, "remove", "maximized_horz")
                self.root.after(160, self.place_video, window, (x, y, desired_width, height - 46))
        offset_y = y if side else y + margin
        offset_x = x + width - panel_width - (0 if side else margin)

        if frame.get("comment"):
            spare = (width - height * frame["aspect"]) / 2
            panel_height = round(height * 0.18)
            if spare >= panel_width + margin:
                offset_y = y + round(height * 0.38)
            else:
                panel_width = round(width * 0.4)
                offset_x = x + width - panel_width - margin

        style = (frame, panel_width, panel_height, offset_x, offset_y)
        if style == self.render_key:
            return
        self.render_key = style
        self.root.geometry(f"{panel_width}x{panel_height}{offset_x:+d}{offset_y:+d}")
        for widget in self.root.winfo_children():
            widget.destroy()
        label_size = max(11, round(height * 0.014))
        text_size = max(14, round(height * 0.02))
        bg = "#161a22"

        if frame.get("comment"):
            name, text = frame["comment"]
            tk.Label(self.root, text=name, bg=bg, fg="#99d6f3", anchor="w",
                     font=("DejaVu Sans", label_size, "bold")).pack(fill="x", padx=margin, pady=(margin, 3))
            tk.Label(self.root, text=text, bg=bg, fg="#fafafa", justify="left", anchor="nw",
                     font=("DejaVu Sans", text_size, "bold"), wraplength=panel_width - 2 * margin
                     ).pack(fill="both", expand=True, padx=margin, pady=(0, margin))
        else:
            chat = tk.Text(self.root, borderwidth=0, highlightthickness=0, wrap="word",
                           bg=bg, fg="#fafafa", font=("DejaVu Sans", text_size if side else label_size),
                           padx=margin, pady=margin)
            chat.tag_configure("author", foreground="#99d6f3", spacing1=4)
            if side and not frame.get("chat"):
                chat.insert("end", "Waiting for chat")
            for name, text, count in frame.get("chat", ()):
                if name:
                    chat.insert("end", name + "  ", "author")
                chat.insert("end", text + (f" ×{count}" if count > 1 else "") + "\n")
            chat.configure(state="disabled")
            chat.pack(fill="both", expand=True)
            chat.see("end")

        self.root.deiconify()
        self.root.update_idletasks()
        if not self.shaped:
            make_clickthrough(self.root)
            self.shaped = True

    def place_video(self, window, rect):
        if self.dock and self.dock[0] == window:
            move(window, rect)

    def run(self):
        try:
            self.root.after(0, self.poll)
            self.root.mainloop()
        finally:
            self.restore()
            self.root.destroy()


if __name__ == "__main__":
    Window(sys.argv[1]).run()
