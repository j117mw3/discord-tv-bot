import discord
from discord.ui import View, Button
import vlc
import asyncio
import random
import logging
import json
import os
import re
import time
from pathlib import Path
from typing import Optional, List, Dict, Tuple

# ─────────────────────────── LOGGING ───────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("tv_bot")

# ─────────────────────────── CONFIG ────────────────────────────────────────

TV_SHOWS_PATH = r"C:\Shows"
BOT_TOKEN     = os.getenv("TV_BOT_TOKEN", "")
GUILD_ID = int(os.getenv("TV_GUILD_ID") or "0")
TV_CHANNEL_ID = int(os.getenv("TV_CHANNEL_ID") or "0")
VIDEO_EXTENSIONS  = {'.mp4', '.mkv', '.avi', '.mov', '.m4v', '.wmv', '.flv'}
EPISODES_PER_PAGE = 21
SHOWS_PER_PAGE    = 20
STATE_FILE        = "tv_state.json"
SUGGESTIONS_FILE  = "suggestions.json"
HISTORY_FILE      = "watch_history.json"
QUEUE_FILE        = "tv_queue.json"

WATCHDOG_INTERVAL       = 5      # seconds between heartbeat ticks
FULLSCREEN_DELAY        = 1.5
PANEL_REFRESH_DELAY     = 0.5
PROGRESS_BAR_SIZE       = 14
SEEK_SECONDS            = 10
POSITION_MIN_RESTORE_MS = 5_000
POSITION_END_MARGIN_MS  = 10_000
POSITION_SAVE_INTERVAL  = 10.0   # seconds between event-driven position saves
HISTORY_MAX_DISK        = 200
HISTORY_DISPLAY         = 10
NAV_GUARD_SECONDS       = 6
VLC_END_GRACE_SECONDS   = 1.0    # grace window after EndReached for NextItemSet

PANEL_EMBED_TITLE_PREFIX = "📺"

SHUFFLE_OFF      = "off"
SHUFFLE_EPISODES = "episodes"
SHUFFLE_SHOWS    = "shows"
VALID_SHUFFLE_MODES = {SHUFFLE_OFF, SHUFFLE_EPISODES, SHUFFLE_SHOWS}

ARTWORK_NAMES = [
    "poster.jpg", "poster.png", "folder.jpg", "folder.png",
    "banner.jpg", "banner.png", "fanart.jpg", "fanart.png",
    "show.jpg",   "show.png",
]

IGNORED_EXTENSIONS = {
    '.srt', '.sub', '.ass', '.ssa', '.vtt', '.idx', '.sup',
    '.pgs', '.usf', '.smi', '.mpl', '.dks',
    '.nfo', '.xml', '.txt', '.jpg', '.jpeg', '.png', '.gif',
    '.tbn', '.webp', '.bmp', '.ico',
    '.db', '.ini', '.sfv', '.md5', '.nzb', '.tmp',
}

TRIGGER_LABELS: Dict[str, str] = {
    "selected":     "picked",
    "skipped":      "skipped to",
    "prev":         "went back to",
    "auto:ended":   "auto-played",
    "auto:shuffle": "shuffled to",
    "auto:queue":   "from queue",
    "restore":      "restored",
}

# ─────────────────────────── NATURAL SORT ──────────────────────────────────

def _natural_key(name: str) -> list:
    return [int(c) if c.isdigit() else c.lower()
            for c in re.split(r'(\d+)', name)]


# ─────────────────────────── ARTWORK LOOKUP ────────────────────────────────

def find_show_art(show_name: str) -> Optional[Path]:
    folder = Path(TV_SHOWS_PATH) / show_name
    for name in ARTWORK_NAMES:
        candidate = folder / name
        if candidate.exists():
            return candidate
    return None


# ─────────────────────────── PERSISTENCE — STATE ───────────────────────────

def save_state(player: "TVPlayer") -> None:
    pos_ms = max(0, player.get_time_ms())
    state = {
        "show":         player.current_show,
        "episode":      player.current_index,
        "episode_stem": player.get_current_ep_name() or "",
        "volume":       player.get_volume(),
        "shuffle_mode": player.shuffle_mode,
        "position_ms":  pos_ms,
    }
    player._last_saved_position_ms = pos_ms
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log.warning("Could not save state: %s", e)


def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            raw = json.load(f)
    except Exception:
        return {}
    state: dict = {}
    show = raw.get("show")
    if isinstance(show, str) and show:
        state["show"] = show
    ep = raw.get("episode", 0)
    state["episode"] = ep if isinstance(ep, int) and ep >= 0 else 0
    stem = raw.get("episode_stem", "")
    state["episode_stem"] = stem if isinstance(stem, str) else ""
    vol = raw.get("volume", 70)
    vol = vol if isinstance(vol, int) else 70
    state["volume"] = max(0, min(100, vol))
    smode = raw.get("shuffle_mode", SHUFFLE_OFF)
    state["shuffle_mode"] = smode if smode in VALID_SHUFFLE_MODES else SHUFFLE_OFF
    pos = raw.get("position_ms", 0)
    state["position_ms"] = pos if isinstance(pos, int) and pos >= 0 else 0
    return state


# ─────────────────────────── PERSISTENCE — SUGGESTIONS ─────────────────────

def load_suggestions() -> List[Dict]:
    try:
        with open(SUGGESTIONS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_suggestions(suggestions: List[Dict]) -> None:
    tmp = SUGGESTIONS_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(suggestions, f, indent=2)
        os.replace(tmp, SUGGESTIONS_FILE)
    except Exception as e:
        log.warning("Could not save suggestions: %s", e)


def build_suggestions_embed() -> discord.Embed:
    suggestions = load_suggestions()
    if not suggestions:
        desc = "No suggestions yet — be the first to request a show!"
    else:
        lines = []
        for i, s in enumerate(suggestions, 1):
            date_str = time.strftime("%b %d", time.localtime(s.get("timestamp", 0)))
            lines.append(
                f"**{i}.** {s['show_name']}  ·  by {s['suggested_by']}  ·  {date_str}"
            )
        desc = "\n".join(lines[-20:])
    return discord.Embed(
        title="💡  Show Suggestions",
        description=desc,
        color=0xf0a500,
    ).set_footer(
        text="React ✅ / ❌ on suggestion posts in chat to vote  ·  Click below to add yours"
    )


# ─────────────────────────── PERSISTENCE — HISTORY ─────────────────────────

def load_history() -> List[Dict]:
    try:
        with open(HISTORY_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_history(history: List[Dict]) -> None:
    tmp = HISTORY_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(history[-HISTORY_MAX_DISK:], f, indent=2)
        os.replace(tmp, HISTORY_FILE)
    except Exception as e:
        log.warning("Could not save history: %s", e)


def log_history(
    show: str,
    ep_name: str,
    ep_index: int,
    trigger: str,
    user: str = "Auto",
) -> None:
    if not show or not ep_name:
        return
    entry = {
        "show":      show,
        "episode":   ep_name,
        "index":     ep_index,
        "trigger":   trigger,
        "user":      user,
        "timestamp": time.time(),
    }
    history = load_history()
    history.append(entry)
    _save_history(history)
    log.debug("[History] %s — %s (%s by %s)", show, ep_name, trigger, user)


def build_history_embed() -> discord.Embed:
    history = load_history()
    if not history:
        desc = "Nothing watched yet — pick a show to get started!"
    else:
        lines = []
        for entry in reversed(history[-HISTORY_DISPLAY:]):
            label    = TRIGGER_LABELS.get(entry.get("trigger", ""), entry.get("trigger", ""))
            user     = entry.get("user", "Auto")
            ts       = entry.get("timestamp", 0)
            time_str = time.strftime("%b %d %I:%M %p", time.localtime(ts))
            ep_short = entry["episode"][:45]
            lines.append(
                f"**{entry['show']}**  ·  {ep_short}\n"
                f"↳ *{label}* by **{user}**  ·  {time_str}"
            )
        desc = "\n\n".join(lines)
    return discord.Embed(
        title="📜  Watch History",
        description=desc,
        color=0x2b2d31,
    ).set_footer(text=f"Showing last {HISTORY_DISPLAY} entries (most recent first)")


# ─────────────────────────── PERSISTENCE — QUEUE ───────────────────────────

play_queue: List[Dict] = []


def load_queue() -> None:
    global play_queue
    try:
        with open(QUEUE_FILE) as f:
            data = json.load(f)
        play_queue = data if isinstance(data, list) else []
        if play_queue:
            log.info("Queue restored — %d item(s)", len(play_queue))
    except Exception:
        play_queue = []


def save_queue() -> None:
    tmp = QUEUE_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(play_queue, f, indent=2)
        os.replace(tmp, QUEUE_FILE)
    except Exception as e:
        log.warning("Could not save queue: %s", e)


def add_to_queue(show_name: str, episode_index: int, episode_name: str, added_by: str) -> None:
    play_queue.append({
        "show_name":     show_name,
        "episode_index": episode_index,
        "episode_name":  episode_name,
        "added_by":      added_by,
        "added_at":      time.time(),
    })
    save_queue()
    log.info("Queued: %s ep %d (by %s) — queue size: %d",
             show_name, episode_index + 1, added_by, len(play_queue))


def build_queue_embed() -> discord.Embed:
    if not play_queue:
        desc = "The queue is empty.\nBrowse the library to add shows!"
    else:
        lines = []
        for i, item in enumerate(play_queue, 1):
            lines.append(
                f"**{i}.** {item['show_name']}  ·  Ep {item['episode_index'] + 1}: "
                f"{item['episode_name'][:35]}\n"
                f"↳ added by {item['added_by']}"
            )
        desc = "\n\n".join(lines[:10])
        if len(play_queue) > 10:
            desc += f"\n\n*… and {len(play_queue) - 10} more*"
    return discord.Embed(
        title=f"📑  Watch Queue  ·  {len(play_queue)} item(s)",
        description=desc,
        color=0x5865f2,
    ).set_footer(text="Queue auto-loads when the current episode ends")


# ─────────────────────────── EPISODE COLLECTION ────────────────────────────

def collect_episodes(show_folder: Path) -> List[Path]:
    result:      List[Path] = []
    warned_exts: set        = set()

    def _check(f: Path) -> None:
        ext = f.suffix.lower()
        if ext not in VIDEO_EXTENSIONS and ext not in IGNORED_EXTENSIONS:
            if ext not in warned_exts:
                warned_exts.add(ext)
                log.warning(
                    "Skipping unexpected file type '%s' in '%s' (e.g. '%s')",
                    ext, show_folder.name, f.name,
                )

    root_videos = []
    for item in show_folder.iterdir():
        if item.is_file():
            if item.suffix.lower() in VIDEO_EXTENSIONS:
                root_videos.append(item)
            else:
                _check(item)
    result.extend(sorted(root_videos, key=lambda p: _natural_key(p.name)))

    subfolders = sorted(
        (d for d in show_folder.iterdir() if d.is_dir()),
        key=lambda d: _natural_key(d.name),
    )
    for sub in subfolders:
        sub_videos = []
        for item in sub.rglob("*"):
            if item.is_file():
                if item.suffix.lower() in VIDEO_EXTENSIONS:
                    sub_videos.append(item)
                else:
                    _check(item)
        sub_videos.sort(key=lambda p: _natural_key(str(p.relative_to(sub))))
        result.extend(sub_videos)

    return result


# ─────────────────────────── SHOWS CACHE ───────────────────────────────────

shows_cache: Dict[str, List[Path]] = {}


def load_shows_cache() -> None:
    global shows_cache
    base = Path(TV_SHOWS_PATH)
    if not base.exists():
        log.error("TV Shows path not found: %s", TV_SHOWS_PATH)
        shows_cache = {}
        return
    result: Dict[str, List[Path]] = {}
    for folder in sorted(base.iterdir(), key=lambda p: _natural_key(p.name)):
        if folder.is_dir():
            episodes = collect_episodes(folder)
            if episodes:
                result[folder.name] = episodes
    shows_cache = result
    total_eps = sum(len(v) for v in shows_cache.values())
    log.info("Library loaded — %d shows, %d total episodes", len(shows_cache), total_eps)


def get_shows() -> Dict[str, List[Path]]:
    return shows_cache


def library_stats() -> str:
    n_shows = len(shows_cache)
    n_eps   = sum(len(v) for v in shows_cache.values())
    return f"{n_shows} shows · {n_eps} episodes in library"


# ─────────────────────────── SEASON DETECTION ──────────────────────────────

SeasonEntry = Tuple[str, List[Path]]


def get_show_seasons(show_name: str) -> Tuple[List[SeasonEntry], List[Path]]:
    episodes    = shows_cache.get(show_name, [])
    show_folder = Path(TV_SHOWS_PATH) / show_name
    root_episodes = [ep for ep in episodes if ep.parent == show_folder]
    try:
        subfolders = sorted(
            (d for d in show_folder.iterdir() if d.is_dir()),
            key=lambda d: _natural_key(d.name),
        )
    except OSError:
        return [], episodes
    seasons: List[SeasonEntry] = []
    for sub in subfolders:
        sub_eps = [ep for ep in episodes if sub in ep.parents]
        if sub_eps:
            seasons.append((sub.name, sub_eps))
    return seasons, root_episodes


# ─────────────────────────── TIME / PROGRESS HELPERS ───────────────────────

def format_ms(ms: int) -> str:
    if ms is None or ms < 0:
        return "--:--"
    total_sec = ms // 1000
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes:02}:{seconds:02}"


def progress_bar(current: int, total: int, size: int = PROGRESS_BAR_SIZE) -> str:
    if total <= 0 or current < 0:
        return "░" * size
    filled = max(0, min(size, round((current / total) * size)))
    return "█" * filled + "░" * (size - filled)


# ─────────────────────────── VLC PLAYER ────────────────────────────────────

player_lock = asyncio.Lock()


class TVPlayer:
    def __init__(self) -> None:
        self.instance = vlc.Instance(
            "--file-caching=3000",
            "--network-caching=3000",
            "--disc-caching=3000",
            "--no-sub-autodetect-file",
            "--no-spu",
        )
        self.player      = self.instance.media_player_new()
        self.list_player = self.instance.media_list_player_new()
        self.list_player.set_media_player(self.player)

        self.current_show:            Optional[str]          = None
        self.episodes:                List[Path]             = []
        self.current_index:           int                    = 0
        self.shuffle_mode:            str                    = SHUFFLE_OFF
        self.shuffle_last:            Optional[str]          = None
        self.last_error:              Optional[str]          = None
        self._fullscreen_task:        Optional[asyncio.Task] = None
        self._last_nav_time:          float                  = 0.0
        self._last_saved_position_ms: int                    = -1

        # Event system state
        self._loop:                  Optional[asyncio.AbstractEventLoop] = None
        self._vlc_advanced:          bool  = False  # set by NextItemSet
        self._last_pos_save_time:    float = 0.0    # debounce for TimeChanged
        self._last_playing_evt_time: float = 0.0    # debounce for Playing

        # ── Wire up VLC events ────────────────────────────────────────────
        lp_em = self.list_player.event_manager()
        lp_em.event_attach(
            vlc.EventType.MediaListPlayerNextItemSet,
            self._on_vlc_next_item,
        )

        p_em = self.player.event_manager()
        p_em.event_attach(vlc.EventType.MediaPlayerEncounteredError, self._on_vlc_error)
        p_em.event_attach(vlc.EventType.MediaPlayerEndReached,       self._on_vlc_end_reached)
        p_em.event_attach(vlc.EventType.MediaPlayerLengthChanged,    self._on_vlc_length_changed)
        p_em.event_attach(vlc.EventType.MediaPlayerTimeChanged,      self._on_vlc_time_changed)
        p_em.event_attach(vlc.EventType.MediaPlayerPaused,           self._on_vlc_paused)
        p_em.event_attach(vlc.EventType.MediaPlayerPlaying,          self._on_vlc_playing)
        p_em.event_attach(vlc.EventType.MediaPlayerMediaChanged,     self._on_vlc_media_changed)

    # ── Thread-safe dispatch helper ────────────────────────────────────────

    def _dispatch(self, coro) -> None:
        """Schedule a coroutine on the asyncio loop from VLC's thread."""
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(coro, self._loop)

    # ── VLC event callbacks (VLC's internal thread) ────────────────────────

    def _on_vlc_next_item(self, event) -> None:
        self._vlc_advanced = True
        self._dispatch(self._handle_auto_advance())

    def _on_vlc_end_reached(self, event) -> None:
        self._dispatch(self._handle_end_reached())

    def _on_vlc_error(self, event) -> None:
        self._dispatch(self._handle_error())

    def _on_vlc_length_changed(self, event) -> None:
        """Duration is now known — refresh so the progress bar fills in."""
        self._dispatch(update_panel())

    def _on_vlc_time_changed(self, event) -> None:
        """Very frequent — debounce to at most once per POSITION_SAVE_INTERVAL."""
        if time.monotonic() - self._last_pos_save_time >= POSITION_SAVE_INTERVAL:
            self._dispatch(self._handle_time_changed())

    def _on_vlc_paused(self, event) -> None:
        """Paused from anywhere (PC keyboard, VLC window, Discord button)."""
        self._dispatch(update_panel())

    def _on_vlc_playing(self, event) -> None:
        """Resume / seek / initial play — debounced to avoid flood."""
        now = time.monotonic()
        if now - self._last_playing_evt_time >= 2.0:
            self._last_playing_evt_time = now
            self._dispatch(update_panel())

    def _on_vlc_media_changed(self, event) -> None:
        """New file loaded into the player."""
        self._dispatch(update_panel())

    # ── Async handlers (asyncio loop) ─────────────────────────────────────

    async def _handle_auto_advance(self) -> None:
        """
        VLC auto-advanced mid-playlist.  Sync current_index, log history,
        and pop the queue if one is waiting.
        """
        if self.nav_guard_active():
            return

        actual_idx = self.get_actual_ep_index()
        if actual_idx < 0 or actual_idx == self.current_index:
            return

        old_idx            = self.current_index
        self.current_index = actual_idx
        ep_name            = self.get_current_ep_name() or ""
        log.info("[VLC Event] Auto-advanced: ep %d → ep %d (%s)",
                 old_idx + 1, actual_idx + 1, ep_name)
        log_history(self.current_show, ep_name, actual_idx, "auto:ended", user="Auto")
        save_state(self)

        if play_queue and self.shuffle_mode == SHUFFLE_OFF:
            shows = get_shows()
            next_item = play_queue.pop(0)
            save_queue()
            q_show = next_item["show_name"]
            q_ep   = next_item["episode_index"]
            q_user = next_item.get("added_by", "Auto")
            if q_show in shows:
                log.info("[Queue] Loading on ep transition: %s ep %d", q_show, q_ep + 1)
                async with player_lock:
                    self.load_show(q_show, shows[q_show], start_index=q_ep)
                log_history(q_show, shows[q_show][q_ep].stem, q_ep, "auto:queue", user=q_user)
                channel = await get_tv_channel()
                await repost_panel(channel)
                return
            else:
                log.warning("[Queue] '%s' not in library — skipping item", q_show)

        await update_panel()

    async def _handle_end_reached(self) -> None:
        """
        Any media file finished.  Wait briefly for NextItemSet; if it doesn't
        arrive we are at the true end of the playlist and handle
        shuffle/queue/restart ourselves.
        """
        await asyncio.sleep(VLC_END_GRACE_SECONDS)

        if self._vlc_advanced:
            self._vlc_advanced = False
            return

        if not self.current_show:
            return

        log.info("[VLC Event] End of show: %s", self.current_show)
        shows = get_shows()

        if self.shuffle_mode == SHUFFLE_EPISODES:
            show_name = self.pick_shuffle_show()
            if show_name:
                episodes = shows[show_name]
                ep_index = random.randint(0, len(episodes) - 1)
                async with player_lock:
                    self.load_show(show_name, episodes, start_index=ep_index)
                log_history(show_name, episodes[ep_index].stem, ep_index,
                            "auto:shuffle", user="Auto")
                log.info("[Shuffle:Eps] → %s ep %d", show_name, ep_index + 1)

        elif self.shuffle_mode == SHUFFLE_SHOWS:
            show_name = self.pick_shuffle_show()
            if show_name:
                episodes = shows[show_name]
                ep_index = random.randint(0, len(episodes) - 1)
                async with player_lock:
                    self.load_show(show_name, episodes, start_index=ep_index)
                log_history(show_name, episodes[ep_index].stem, ep_index,
                            "auto:shuffle", user="Auto")
                log.info("[Shuffle:Show] → %s ep %d", show_name, ep_index + 1)

        else:
            if play_queue:
                next_item = play_queue.pop(0)
                save_queue()
                q_show = next_item["show_name"]
                q_ep   = next_item["episode_index"]
                q_user = next_item.get("added_by", "Auto")
                if q_show in shows:
                    log.info("[Queue] Auto-loading at end of show: %s ep %d",
                             q_show, q_ep + 1)
                    async with player_lock:
                        self.load_show(q_show, shows[q_show], start_index=q_ep)
                    log_history(q_show, shows[q_show][q_ep].stem, q_ep,
                                "auto:queue", user=q_user)
                else:
                    log.warning("[Queue] '%s' not in library — falling back to restart", q_show)
                    if self.current_show in shows:
                        async with player_lock:
                            self.load_show(self.current_show, shows[self.current_show],
                                           start_index=0)
                        log_history(self.current_show,
                                    shows[self.current_show][0].stem, 0,
                                    "auto:ended", user="Auto")
            elif self.current_show in shows:
                log.info("[VLC Event] %s finished — restarting from ep 1", self.current_show)
                async with player_lock:
                    self.load_show(self.current_show, shows[self.current_show], start_index=0)
                log_history(self.current_show, shows[self.current_show][0].stem, 0,
                            "auto:ended", user="Auto")

        channel = await get_tv_channel()
        await repost_panel(channel)

    async def _handle_error(self) -> None:
        """
        VLC hit a playback error.  Post a silent notification to the TV
        channel and attempt to auto-skip to the next episode.
        """
        if self.last_error is not None:
            return  # Already handling — don't double-fire.

        ep_name = self.get_current_ep_name() or "unknown file"
        self.last_error = f"VLC error on: {ep_name}"
        log.error("[VLC Event] Error — %s", ep_name)

        channel = await get_tv_channel()
        try:
            await channel.send(
                embed=discord.Embed(
                    title="⚠️  Playback Error",
                    description=(
                        f"VLC hit an error on:\n**{ep_name}**\n\n"
                        "Attempting to skip to the next episode…"
                    ),
                    color=0xe74c3c,
                ),
                silent=True,   # no ping
            )
        except Exception as exc:
            log.warning("Could not post error message: %s", exc)

        if self.episodes and self.current_index < len(self.episodes) - 1:
            await asyncio.sleep(1.0)
            async with player_lock:
                self.next_episode()
            self.last_error = None
            log.info("[VLC Event] Auto-skipped past error to ep %d",
                     self.current_index + 1)

        await update_panel()

    async def _handle_time_changed(self) -> None:
        """Debounced position save."""
        now = time.monotonic()
        if now - self._last_pos_save_time < POSITION_SAVE_INTERVAL:
            return
        self._last_pos_save_time = now
        if self.get_time_ms() > 0:
            save_state(self)

    # ── Internal helpers ───────────────────────────────────────────────────

    def _set_fullscreen(self) -> None:
        if self._fullscreen_task and not self._fullscreen_task.done():
            self._fullscreen_task.cancel()
        async def _do() -> None:
            await asyncio.sleep(FULLSCREEN_DELAY)
            self.player.set_fullscreen(True)
        self._fullscreen_task = asyncio.create_task(_do())

    def _stamp_nav(self) -> None:
        self._last_nav_time = time.monotonic()

    def nav_guard_active(self) -> bool:
        return (time.monotonic() - self._last_nav_time) < NAV_GUARD_SECONDS

    # ── Core playback ──────────────────────────────────────────────────────

    def play_index(self, index: int) -> None:
        if not self.episodes:
            return
        self.last_error    = None
        self.current_index = max(0, min(index, len(self.episodes) - 1))
        self._stamp_nav()
        self.list_player.play_item_at_index(self.current_index)
        save_state(self)

    def load_show(self, show_name: str, episodes: List[Path], start_index: int = 0) -> None:
        if not episodes:
            log.warning("load_show called with empty episode list for '%s' — ignoring", show_name)
            return
        self.last_error    = None
        self._vlc_advanced = False
        try:
            media_list = self.instance.media_list_new()
            for ep in episodes:
                media = self.instance.media_new(str(ep))
                media.add_option(":avcodec-hw=none")
                media.add_option(":no-avcodec-dr")
                media.add_option(":no-spu")
                media.add_option(":no-sub-autodetect-file")
                media_list.add_media(media)
            self.list_player.set_media_list(media_list)
            self.current_show  = show_name
            self.episodes      = episodes
            self.current_index = max(0, min(start_index, len(episodes) - 1))
            self._stamp_nav()
            self.list_player.play_item_at_index(self.current_index)
            self._set_fullscreen()
            log.info("Playing: %s — ep %d/%d", show_name, self.current_index + 1, len(episodes))
            save_state(self)
        except Exception as e:
            self.last_error = str(e)
            log.error("load_show failed: %s", e)

    def restore_position(self, position_ms: int) -> None:
        if position_ms < POSITION_MIN_RESTORE_MS:
            return
        async def _do() -> None:
            for _ in range(10):
                await asyncio.sleep(0.5)
                dur = self.player.get_length()
                if dur > 0:
                    if position_ms < dur - POSITION_END_MARGIN_MS:
                        self.player.set_time(position_ms)
                        log.info("Restored position: %s", format_ms(position_ms))
                    else:
                        log.info("Saved position %s near end — starting from beginning",
                                 format_ms(position_ms))
                    return
            log.warning("Could not restore position — episode never reported a duration")
        asyncio.create_task(_do())

    def next_episode(self) -> None:
        if not self.episodes:
            return
        if self.current_index < len(self.episodes) - 1:
            self.play_index(self.current_index + 1)
        else:
            log.info("End of show — wrapping to ep 1")
            self.play_index(0)

    def prev_episode(self) -> None:
        if self.current_index > 0:
            self.play_index(self.current_index - 1)

    def toggle_pause(self) -> None:
        self.player.pause()
        log.info("Playback toggled — now %s", "paused" if self.is_paused() else "playing")
        save_state(self)

    def seek_relative(self, seconds: int) -> None:
        cur = self.player.get_time()
        dur = self.player.get_length()
        if cur < 0 or dur <= 0:
            return
        new_ms = max(0, min(dur - 1000, cur + seconds * 1000))
        self.player.set_time(new_ms)

    def set_volume(self, pct: int) -> None:
        clamped = max(0, min(100, pct))
        old     = self.get_volume()
        self.player.audio_set_volume(clamped)
        if clamped != old:
            save_state(self)

    # ── Getters ────────────────────────────────────────────────────────────

    def get_volume(self) -> int:
        vol = self.player.audio_get_volume()
        return vol if vol >= 0 else 70

    def get_state(self):
        return self.list_player.get_state()

    def is_paused(self) -> bool:
        return self.player.get_state() == vlc.State.Paused

    def get_current_ep_index(self) -> int:
        return self.current_index

    def get_current_ep_name(self) -> Optional[str]:
        if not self.episodes or self.current_index >= len(self.episodes):
            return None
        return self.episodes[self.current_index].stem

    def get_time_ms(self) -> int:
        return self.player.get_time()

    def get_length_ms(self) -> int:
        return self.player.get_length()

    def get_actual_ep_index(self) -> int:
        """Match VLC's currently playing MRL back to our episode list."""
        if not self.episodes:
            return -1
        media = self.player.get_media()
        if not media:
            return -1
        try:
            mrl = media.get_mrl()
            for i, ep in enumerate(self.episodes):
                if ep.as_uri() == mrl:
                    return i
        except Exception:
            pass
        return -1

    # ── Shuffle ────────────────────────────────────────────────────────────

    def pick_shuffle_show(self) -> Optional[str]:
        shows = get_shows()
        if not shows:
            return None
        choices = [s for s in shows if s != self.shuffle_last]
        if not choices:
            choices = list(shows.keys())
        pick = random.choice(choices)
        self.shuffle_last = pick
        return pick

    def pick_random_episode_in_current_show(self) -> int:
        if not self.episodes:
            return 0
        return random.randint(0, len(self.episodes) - 1)


tv = TVPlayer()

# ─────────────────────────── BOT SETUP ─────────────────────────────────────

intents          = discord.Intents.default()
intents.messages = True
bot              = discord.Client(intents=intents)

panel_message: Optional[discord.Message]  = None
_ready_called: bool                        = False
_watchdog_task                             = None
_panel_view:   Optional["MainControlView"] = None
repost_lock    = asyncio.Lock()


# ─────────────────────────── EMBED BUILDER ─────────────────────────────────

MODE_LABELS = {
    SHUFFLE_OFF:      "Normal",
    SHUFFLE_EPISODES: "Shuffle Episodes",
    SHUFFLE_SHOWS:    "Shuffle in Show",
}


def build_embed() -> discord.Embed:
    if not tv.current_show:
        e = discord.Embed(
            title=f"{PANEL_EMBED_TITLE_PREFIX}  TV Remote",
            description="Nothing playing — click **📺 Pick Show** to get started!",
            color=0x2b2d31,
        )
        e.set_footer(text=library_stats())
        return e

    ep_idx  = tv.get_current_ep_index()
    ep_tot  = len(tv.episodes)
    ep_name = tv.get_current_ep_name() or "Unknown"
    vol     = tv.get_volume()
    cur_ms  = tv.get_time_ms()
    len_ms  = tv.get_length_ms()
    paused  = tv.is_paused()
    status  = "⏸  Paused" if paused else "▶  Playing"
    mode    = MODE_LABELS.get(tv.shuffle_mode, "Normal")

    shuffle_icon = "" if tv.shuffle_mode == SHUFFLE_OFF else (
        "  🔀" if tv.shuffle_mode == SHUFFLE_EPISODES else "  🎲"
    )

    if paused:
        color = 0xf0a500
    elif tv.shuffle_mode != SHUFFLE_OFF:
        color = 0x57f287
    else:
        color = 0x5865f2

    if len_ms > 0:
        bar      = progress_bar(cur_ms, len_ms)
        progress = f"`{format_ms(cur_ms)}` {bar} `{format_ms(len_ms)}`"
    else:
        progress = "`--:-- " + "░" * PROGRESS_BAR_SIZE + " --:--`"

    e = discord.Embed(
        title=f"{PANEL_EMBED_TITLE_PREFIX}  {tv.current_show}{shuffle_icon}",
        color=color,
    )
    e.add_field(name="Status",      value=status,                    inline=True)
    e.add_field(name="Episode",     value=f"{ep_idx+1} of {ep_tot}", inline=True)
    e.add_field(name="Mode",        value=mode,                      inline=True)
    e.add_field(name="Volume",      value=f"🔊 {vol}%",               inline=True)
    e.add_field(name="Now Playing", value=f"**{ep_name}**",          inline=False)
    e.add_field(name="Progress",    value=progress,                  inline=False)

    if play_queue:
        q   = play_queue[0]
        qty = f"+{len(play_queue)-1} more" if len(play_queue) > 1 else "only item"
        e.add_field(
            name="⏭  Up Next (Queue)",
            value=(
                f"**{q['show_name']}** — Ep {q['episode_index']+1}: {q['episode_name'][:40]}\n"
                f"({qty} in queue)"
            ),
            inline=False,
        )

    if tv.last_error:
        e.add_field(name="⚠️ Error", value=tv.last_error[:200], inline=False)

    footer = library_stats()
    if tv.shuffle_mode == SHUFFLE_SHOWS:
        footer += "  ·  Random episode in show, then new show on end"
    e.set_footer(text=footer)
    return e


# ─────────────────────────── PANEL HELPERS ─────────────────────────────────

async def get_tv_channel():
    return bot.get_channel(TV_CHANNEL_ID) or await bot.fetch_channel(TV_CHANNEL_ID)


async def repost_panel(channel) -> None:
    """
    Delete the current panel and send a brand-new one at the bottom of the
    channel so it's always the most recent message and easy to see.

    A lock (repost_lock) ensures only one repost runs at a time — VLC events,
    on_message, the watchdog, and button callbacks can all safely call this
    concurrently without ever creating duplicate panels.

    Every send uses silent=True so nobody gets pinged.
    """
    global panel_message, _panel_view
    async with repost_lock:
        old = panel_message
        panel_message = None          # Clear immediately; no race can see stale ref.
        if old:
            try:
                await old.delete()
            except (discord.NotFound, discord.Forbidden):
                pass
        _panel_view   = MainControlView()
        panel_message = await channel.send(
            embed=build_embed(), view=_panel_view.sync_state(), silent=True
        )


async def update_panel() -> None:
    """
    Edit the existing panel message in-place (cheaper than a full repost).

    If the message is missing for any reason — deleted externally, never
    created yet, lost due to a reconnect — fall back to repost_panel so the
    channel is never left without a working control panel.
    """
    global panel_message, _panel_view
    if not panel_message:
        # Panel is gone — restore it silently rather than doing nothing.
        try:
            channel = await get_tv_channel()
            await repost_panel(channel)
        except Exception as e:
            log.warning("update_panel: could not repost missing panel: %s", e)
        return
    if _panel_view is None:
        _panel_view = MainControlView()
    try:
        await panel_message.edit(
            embed=build_embed(), view=_panel_view.sync_state()
        )
    except discord.NotFound:
        # Deleted between our existence-check and the edit call.
        log.info("Panel message not found during update — reposting")
        panel_message = None
        _panel_view   = None
        try:
            channel = await get_tv_channel()
            await repost_panel(channel)
        except Exception as e:
            log.warning("update_panel: repost after NotFound failed: %s", e)
    except discord.HTTPException as e:
        log.warning("update_panel HTTP error (will retry next cycle): %s", e)


# ─────────────────────────── WATCHDOG TASK ─────────────────────────────────
# Now just a heartbeat — all discrete state changes are event-driven above.
# Its only jobs are:
#   1. Keep the progress bar ticking every 5 seconds.
#   2. Act as a last-resort safety net: if the panel is somehow gone and
#      no event has caught it yet, update_panel will repost it.

async def playback_watchdog() -> None:
    while True:
        await asyncio.sleep(WATCHDOG_INTERVAL)
        try:
            await update_panel()
        except Exception as e:
            log.error("[Watchdog] Unhandled exception: %s", e, exc_info=True)


# ─────────────────────────── STARTUP CLEANUP ───────────────────────────────

async def cleanup_old_panels(channel) -> None:
    """
    Scan the last 50 messages and delete any panel embeds left behind by
    previous bot sessions.  Guarantees we start with exactly zero old panels
    before repost_panel creates the fresh one.
    """
    deleted = 0
    async for msg in channel.history(limit=50):
        if msg.author.id != bot.user.id:
            continue
        if (msg.embeds
                and msg.embeds[0].title
                and msg.embeds[0].title.startswith(PANEL_EMBED_TITLE_PREFIX)):
            try:
                await msg.delete()
                deleted += 1
            except (discord.Forbidden, discord.NotFound):
                pass
    if deleted:
        log.info("Cleaned up %d old panel message(s)", deleted)


# ─────────────────────────── SUGGESTION MODAL ──────────────────────────────

class SuggestionModal(discord.ui.Modal, title="Suggest a Show"):
    show_input = discord.ui.TextInput(
        label="Show Name",
        placeholder="e.g. Breaking Bad, The Sopranos, Severance…",
        min_length=1,
        max_length=100,
    )

    async def on_submit(self, inter: discord.Interaction) -> None:
        name = self.show_input.value.strip()
        if not name:
            await inter.response.send_message("Please enter a show name.", ephemeral=True)
            return

        suggestions = load_suggestions()
        entry: Dict = {
            "show_name":    name,
            "suggested_by": inter.user.display_name,
            "timestamp":    time.time(),
            "message_id":   None,
        }
        suggestions.append(entry)
        save_suggestions(suggestions)

        try:
            channel = await get_tv_channel()
            msg = await channel.send(
                embed=discord.Embed(
                    title="💡  New Show Suggestion",
                    description=f"**{name}**\nSuggested by {inter.user.display_name}",
                    color=0xf0a500,
                ).set_footer(text="React ✅ to upvote  ·  React ❌ to downvote"),
                silent=True,   # no ping
            )
            await msg.add_reaction("✅")
            await msg.add_reaction("❌")
            suggestions[-1]["message_id"] = msg.id
            save_suggestions(suggestions)
        except Exception as e:
            log.warning("Could not post suggestion message: %s", e)

        await inter.response.send_message(
            f"✅ **{name}** has been posted to chat for everyone to vote on!",
            ephemeral=True,
        )


# ─────────────────────────── SUGGESTIONS VIEW ──────────────────────────────

class SuggestionsView(View):
    def __init__(self) -> None:
        super().__init__(timeout=120)

    @discord.ui.button(label="➕  Suggest a Show", style=discord.ButtonStyle.primary, row=0)
    async def add_suggestion(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_modal(SuggestionModal())


# ─────────────────────────── HISTORY VIEW ──────────────────────────────────

class HistoryView(View):
    def __init__(self) -> None:
        super().__init__(timeout=120)


# ─────────────────────────── QUEUE VIEW ────────────────────────────────────

class QueueView(View):
    def __init__(self) -> None:
        super().__init__(timeout=120)
        self._sync_buttons()

    def _sync_buttons(self) -> "QueueView":
        for item in self.children:
            cid = getattr(item, "custom_id", None)
            if cid in ("qv_playnext", "qv_clear"):
                item.disabled = len(play_queue) == 0
        return self

    @discord.ui.button(label="➕  Browse to Add", style=discord.ButtonStyle.primary,
                       custom_id="qv_browse", row=0)
    async def browse_to_add(self, inter: discord.Interaction, btn: Button) -> None:
        shows = get_shows()
        if not shows:
            return await inter.response.send_message("No shows found!", ephemeral=True)
        await inter.response.edit_message(
            embed=show_browser_embed(shows, 0, queue_mode=True),
            view=ShowBrowserView(shows, 0, queue_mode=True),
            attachments=[],
        )

    @discord.ui.button(label="▶  Play Next Now", style=discord.ButtonStyle.success,
                       custom_id="qv_playnext", row=0)
    async def play_next(self, inter: discord.Interaction, btn: Button) -> None:
        if not play_queue:
            return await inter.response.edit_message(
                embed=build_queue_embed(), view=self._sync_buttons()
            )
        shows  = get_shows()
        item   = play_queue.pop(0)
        save_queue()
        q_show = item["show_name"]
        q_ep   = item["episode_index"]
        if q_show not in shows:
            await inter.response.edit_message(
                embed=discord.Embed(
                    title="⚠️  Show Not Found",
                    description=f"**{q_show}** is no longer in the library. Item removed.",
                    color=0xe74c3c,
                ),
                view=self._sync_buttons(),
            )
            return
        async with player_lock:
            tv.load_show(q_show, shows[q_show], start_index=q_ep)
        log_history(q_show, shows[q_show][q_ep].stem, q_ep, "auto:queue",
                    user=inter.user.display_name)
        await inter.response.edit_message(
            embed=discord.Embed(
                title="▶  Loading from Queue",
                description=(
                    f"**{q_show}**\n"
                    f"Ep {q_ep + 1}: {item['episode_name']}\n\n"
                    f"{len(play_queue)} item(s) remaining in queue."
                ),
                color=0x57f287,
            ),
            view=None,
            attachments=[],
        )
        channel = await get_tv_channel()
        await repost_panel(channel)

    @discord.ui.button(label="🗑  Clear Queue", style=discord.ButtonStyle.danger,
                       custom_id="qv_clear", row=0)
    async def clear_queue(self, inter: discord.Interaction, btn: Button) -> None:
        play_queue.clear()
        save_queue()
        log.info("Queue cleared by %s", inter.user.display_name)
        await inter.response.edit_message(
            embed=build_queue_embed(), view=self._sync_buttons()
        )


# ─────────────────────────── MAIN CONTROL VIEW ─────────────────────────────

class MainControlView(View):
    """
    Row 0: ⏮ Prev Ep | ◀10s | ⏸/▶ Pause | 10s▶ | ⏭ Skip Ep
    Row 1: 🔉 Vol - | 🔊 Vol +
    Row 2: 📺 Pick/Switch Show | 🔀 Shuffle (cycles) | 🔄 Refresh Library
    Row 3: 💡 Suggestions | 📜 History | 📑 Queue (N)
    """
    def __init__(self) -> None:
        super().__init__(timeout=None)

    def sync_state(self) -> "MainControlView":
        for item in self.children:
            cid = getattr(item, 'custom_id', None)
            if cid == 'tv_pause':
                if tv.is_paused():
                    item.label = "▶  Resume"
                    item.style = discord.ButtonStyle.success
                else:
                    item.label = "⏸  Pause"
                    item.style = discord.ButtonStyle.primary
            elif cid == 'tv_shuffle':
                if tv.shuffle_mode == SHUFFLE_EPISODES:
                    item.label = "🔀  Shuffle: Episodes"
                    item.style = discord.ButtonStyle.success
                elif tv.shuffle_mode == SHUFFLE_SHOWS:
                    item.label = "🎲  Shuffle: In Show"
                    item.style = discord.ButtonStyle.success
                else:
                    item.label = "🔀  Shuffle: OFF"
                    item.style = discord.ButtonStyle.secondary
            elif cid == 'tv_shows':
                item.label = "📺  Switch Show" if tv.current_show else "📺  Pick Show"
            elif cid == 'tv_queue':
                count = len(play_queue)
                item.label = f"📑  Queue ({count})" if count else "📑  Queue"
                item.style = discord.ButtonStyle.success if count else discord.ButtonStyle.secondary
        return self

    # ── Row 0 ─────────────────────────────────────────────────────────────

    @discord.ui.button(label="⏮  Prev Ep", style=discord.ButtonStyle.secondary,
                       custom_id="tv_prev", row=0)
    async def prev_ep(self, inter: discord.Interaction, btn: Button) -> None:
        if not tv.current_show:
            return await inter.response.send_message("Nothing is playing.", ephemeral=True)
        if tv.current_index == 0:
            return await inter.response.send_message("Already on episode 1.", ephemeral=True)
        async with player_lock:
            tv.prev_episode()
        await asyncio.sleep(PANEL_REFRESH_DELAY)
        log_history(tv.current_show, tv.get_current_ep_name() or "", tv.current_index, "prev",
                    user=inter.user.display_name)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(label="◀ 10s", style=discord.ButtonStyle.secondary,
                       custom_id="tv_seekback", row=0)
    async def seek_back(self, inter: discord.Interaction, btn: Button) -> None:
        if not tv.current_show:
            return await inter.response.send_message("Nothing is playing.", ephemeral=True)
        tv.seek_relative(-SEEK_SECONDS)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(label="⏸  Pause", style=discord.ButtonStyle.primary,
                       custom_id="tv_pause", row=0)
    async def pause_play(self, inter: discord.Interaction, btn: Button) -> None:
        if not tv.current_show:
            return await inter.response.send_message("Nothing is playing.", ephemeral=True)
        async with player_lock:
            tv.toggle_pause()
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(label="10s ▶", style=discord.ButtonStyle.secondary,
                       custom_id="tv_seekfwd", row=0)
    async def seek_fwd(self, inter: discord.Interaction, btn: Button) -> None:
        if not tv.current_show:
            return await inter.response.send_message("Nothing is playing.", ephemeral=True)
        tv.seek_relative(SEEK_SECONDS)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(label="Skip Ep ⏭", style=discord.ButtonStyle.secondary,
                       custom_id="tv_skip", row=0)
    async def next_ep(self, inter: discord.Interaction, btn: Button) -> None:
        if not tv.current_show:
            return await inter.response.send_message("Nothing is playing.", ephemeral=True)

        if tv.shuffle_mode == SHUFFLE_EPISODES:
            async with player_lock:
                show_name = tv.pick_shuffle_show()
                if show_name:
                    episodes = get_shows()[show_name]
                    ep_index = random.randint(0, len(episodes) - 1)
                    tv.load_show(show_name, episodes, start_index=ep_index)
                    log_history(show_name, episodes[ep_index].stem, ep_index, "auto:shuffle",
                                user=inter.user.display_name)
        elif tv.shuffle_mode == SHUFFLE_SHOWS:
            async with player_lock:
                ep_index = tv.pick_random_episode_in_current_show()
                tv.play_index(ep_index)
                log_history(tv.current_show, tv.get_current_ep_name() or "", ep_index,
                            "auto:shuffle", user=inter.user.display_name)
        else:
            async with player_lock:
                tv.next_episode()
            await asyncio.sleep(PANEL_REFRESH_DELAY)
            log_history(tv.current_show, tv.get_current_ep_name() or "", tv.current_index,
                        "skipped", user=inter.user.display_name)

        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    # ── Row 1 ─────────────────────────────────────────────────────────────

    @discord.ui.button(label="🔉  Vol -", style=discord.ButtonStyle.secondary,
                       custom_id="tv_vold", row=1)
    async def vol_down(self, inter: discord.Interaction, btn: Button) -> None:
        async with player_lock:
            tv.set_volume(tv.get_volume() - 10)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(label="🔊  Vol +", style=discord.ButtonStyle.secondary,
                       custom_id="tv_volu", row=1)
    async def vol_up(self, inter: discord.Interaction, btn: Button) -> None:
        async with player_lock:
            tv.set_volume(tv.get_volume() + 10)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    # ── Row 2 ─────────────────────────────────────────────────────────────

    @discord.ui.button(label="📺  Pick Show", style=discord.ButtonStyle.primary,
                       custom_id="tv_shows", row=2)
    async def switch_show(self, inter: discord.Interaction, btn: Button) -> None:
        shows = get_shows()
        if not shows:
            return await inter.response.send_message("No shows found!", ephemeral=True)
        await inter.response.send_message(
            embed=show_browser_embed(shows, 0),
            view=ShowBrowserView(shows, 0),
            ephemeral=True,
        )

    @discord.ui.button(label="🔀  Shuffle: OFF", style=discord.ButtonStyle.secondary,
                       custom_id="tv_shuffle", row=2)
    async def toggle_shuffle(self, inter: discord.Interaction, btn: Button) -> None:
        if tv.shuffle_mode == SHUFFLE_OFF:
            tv.shuffle_mode = SHUFFLE_EPISODES
        elif tv.shuffle_mode == SHUFFLE_EPISODES:
            tv.shuffle_mode = SHUFFLE_SHOWS
        else:
            tv.shuffle_mode = SHUFFLE_OFF
        log.info("Shuffle → %s", tv.shuffle_mode)
        save_state(tv)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(label="🔄  Refresh Library", style=discord.ButtonStyle.secondary,
                       custom_id="tv_refresh", row=2)
    async def refresh_library(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.defer(ephemeral=True)
        old_show = tv.current_show
        load_shows_cache()
        shows = get_shows()
        channel = await get_tv_channel()
        if old_show:
            if old_show not in shows:
                tv.last_error = f"'{old_show}' not found in library after refresh."
                log.warning("Current show '%s' missing after library refresh", old_show)
                await repost_panel(channel)
                await inter.edit_original_response(
                    content=f"⚠️ Library refreshed, but **{old_show}** is no longer found."
                )
            else:
                tv.episodes      = shows[old_show]
                tv.current_index = min(tv.current_index, len(tv.episodes) - 1)
                await repost_panel(channel)
                await inter.edit_original_response(
                    content=f"✅ Library refreshed — {library_stats()}"
                )
        else:
            await repost_panel(channel)
            await inter.edit_original_response(
                content=f"✅ Library refreshed — {library_stats()}"
            )

    # ── Row 3 ─────────────────────────────────────────────────────────────

    @discord.ui.button(label="💡  Suggestions", style=discord.ButtonStyle.secondary,
                       custom_id="tv_suggestions", row=3)
    async def open_suggestions(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_message(
            embed=build_suggestions_embed(),
            view=SuggestionsView(),
            ephemeral=True,
        )

    @discord.ui.button(label="📜  History", style=discord.ButtonStyle.secondary,
                       custom_id="tv_history", row=3)
    async def open_history(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_message(
            embed=build_history_embed(),
            view=HistoryView(),
            ephemeral=True,
        )

    @discord.ui.button(label="📑  Queue", style=discord.ButtonStyle.secondary,
                       custom_id="tv_queue", row=3)
    async def open_queue(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_message(
            embed=build_queue_embed(),
            view=QueueView(),
            ephemeral=True,
        )


# ─────────────────────────── SHOW BROWSER ──────────────────────────────────

def show_browser_embed(
    shows: Dict[str, List[Path]],
    page: int,
    queue_mode: bool = False,
) -> discord.Embed:
    names    = list(shows.keys())
    total_pg = max(1, (len(names) + SHOWS_PER_PAGE - 1) // SHOWS_PER_PAGE)
    if queue_mode:
        title = f"📑  Add to Queue — Pick a Show  ·  Page {page + 1} of {total_pg}"
        desc  = "Click a show to pick the episode you want to queue.\n🟢 = currently playing"
    else:
        title = f"📺  Pick a Show  ·  Page {page + 1} of {total_pg}"
        desc  = "Click a show to browse its episodes.\n🟢 = currently playing"
    return discord.Embed(title=title, description=desc, color=0x57f287)


class ShowBrowserView(View):
    def __init__(
        self,
        shows: Dict[str, List[Path]],
        page: int = 0,
        queue_mode: bool = False,
    ) -> None:
        super().__init__(timeout=120)
        self.shows      = shows
        self.page       = page
        self.queue_mode = queue_mode

        names = list(shows.keys())
        start = page * SHOWS_PER_PAGE
        end   = min(start + SHOWS_PER_PAGE, len(names))

        for i, name in enumerate(names[start:end]):
            btn = Button(
                label=name[:40],
                style=discord.ButtonStyle.success if name == tv.current_show
                      else discord.ButtonStyle.primary,
                row=i // 5,
            )
            btn.callback = self._make_show_cb(name)
            self.add_item(btn)

        if page > 0:
            b = Button(label="◀ Prev Page", style=discord.ButtonStyle.secondary, row=4)
            b.callback = self._make_page_cb(page - 1)
            self.add_item(b)
        if end < len(names):
            b = Button(label="Next Page ▶", style=discord.ButtonStyle.secondary, row=4)
            b.callback = self._make_page_cb(page + 1)
            self.add_item(b)

    def _make_show_cb(self, show_name: str):
        async def cb(inter: discord.Interaction) -> None:
            shows = get_shows()
            if show_name not in shows:
                await inter.response.edit_message(
                    embed=discord.Embed(
                        title="⚠️  Show Not Found",
                        description=(
                            f"**{show_name}** is no longer in the library.\n"
                            "The library may have been refreshed. Please reopen the browser."
                        ),
                        color=0xe74c3c,
                    ),
                    view=None, attachments=[],
                )
                return

            seasons, root_episodes = get_show_seasons(show_name)
            art = find_show_art(show_name)

            if seasons:
                embed = season_browser_embed(show_name, seasons, root_episodes,
                                             queue_mode=self.queue_mode)
                view  = SeasonBrowserView(show_name, seasons, root_episodes,
                                          queue_mode=self.queue_mode)
            else:
                episodes = shows[show_name]
                embed    = episode_browser_embed(show_name, episodes, 0,
                                                 queue_mode=self.queue_mode)
                view     = EpisodeBrowserView(show_name, episodes, 0,
                                              queue_mode=self.queue_mode)

            if art:
                f = discord.File(str(art), filename="poster.jpg")
                embed.set_thumbnail(url="attachment://poster.jpg")
                await inter.response.edit_message(embed=embed, view=view, attachments=[f])
            else:
                await inter.response.edit_message(embed=embed, view=view, attachments=[])
        return cb

    def _make_page_cb(self, new_page: int):
        async def cb(inter: discord.Interaction) -> None:
            shows = get_shows()
            await inter.response.edit_message(
                embed=show_browser_embed(shows, new_page, queue_mode=self.queue_mode),
                view=ShowBrowserView(shows, new_page, queue_mode=self.queue_mode),
                attachments=[],
            )
        return cb


# ─────────────────────────── SEASON BROWSER ────────────────────────────────

def season_browser_embed(
    show_name: str,
    seasons: List[SeasonEntry],
    root_episodes: List[Path],
    queue_mode: bool = False,
) -> discord.Embed:
    lines = []
    if root_episodes:
        lines.append(f"📄 **Loose Episodes** — {len(root_episodes)} ep")
    for folder_name, eps in seasons:
        lines.append(f"📁 **{folder_name}** — {len(eps)} ep")
    title = (
        f"📑  {show_name}  ·  Select Season to Queue"
        if queue_mode else
        f"📺  {show_name}  ·  Select Season"
    )
    return discord.Embed(
        title=title,
        description="\n".join(lines),
        color=0x5865f2,
    ).set_footer(text="Click a season to see its episodes")


class SeasonBrowserView(View):
    def __init__(
        self,
        show_name: str,
        seasons: List[SeasonEntry],
        root_episodes: List[Path],
        queue_mode: bool = False,
    ) -> None:
        super().__init__(timeout=120)
        self.show_name     = show_name
        self.seasons       = seasons
        self.root_episodes = root_episodes
        self.queue_mode    = queue_mode

        items: List[Tuple[str, List[Path]]] = []
        if root_episodes:
            items.append(("📄 Loose Episodes", root_episodes))
        for folder_name, eps in seasons:
            items.append((f"📁 {folder_name}", eps))

        for i, (label, eps) in enumerate(items):
            row = i // 5
            if row > 3:
                break
            btn = Button(label=label[:40], style=discord.ButtonStyle.primary, row=row)
            btn.callback = self._make_season_cb(eps)
            self.add_item(btn)

        back = Button(label="🔙 Shows", style=discord.ButtonStyle.secondary, row=4)
        back.callback = self._back_to_shows
        self.add_item(back)

    def _make_season_cb(self, episodes: List[Path]):
        seasons       = self.seasons
        root_episodes = self.root_episodes
        show_name     = self.show_name
        queue_mode    = self.queue_mode

        async def cb(inter: discord.Interaction) -> None:
            art   = find_show_art(show_name)
            embed = episode_browser_embed(show_name, episodes, 0, queue_mode=queue_mode)
            view  = EpisodeBrowserView(
                show_name, episodes, 0,
                season_context=(seasons, root_episodes),
                queue_mode=queue_mode,
            )
            if art:
                f = discord.File(str(art), filename="poster.jpg")
                embed.set_thumbnail(url="attachment://poster.jpg")
                await inter.response.edit_message(embed=embed, view=view, attachments=[f])
            else:
                await inter.response.edit_message(embed=embed, view=view, attachments=[])
        return cb

    async def _back_to_shows(self, inter: discord.Interaction) -> None:
        shows = get_shows()
        await inter.response.edit_message(
            embed=show_browser_embed(shows, 0, queue_mode=self.queue_mode),
            view=ShowBrowserView(shows, 0, queue_mode=self.queue_mode),
            attachments=[],
        )


# ─────────────────────────── EPISODE BROWSER ───────────────────────────────

def episode_browser_embed(
    show_name: str,
    episodes: List[Path],
    page: int,
    queue_mode: bool = False,
) -> discord.Embed:
    total_pg   = max(1, (len(episodes) + EPISODES_PER_PAGE - 1) // EPISODES_PER_PAGE)
    start      = page * EPISODES_PER_PAGE
    end        = min(start + EPISODES_PER_PAGE, len(episodes))
    current_ep = tv.get_current_ep_index() if tv.current_show == show_name else -1

    lines = []
    for i, ep in enumerate(episodes[start:end]):
        abs_i  = start + i
        marker = "▶ " if abs_i == current_ep else "   "
        lines.append(f"`{abs_i + 1:>3}.`{marker}{ep.stem[:63]}")

    prefix = "📑" if queue_mode else "📺"
    e = discord.Embed(
        title=f"{prefix}  {show_name}  ·  Page {page + 1} of {total_pg}",
        description="\n".join(lines),
        color=0x5865f2,
    )
    footer = (
        f"{len(episodes)} episodes — click to add to queue"
        if queue_mode else
        f"{len(episodes)} episodes total — click to play"
    )
    if current_ep >= 0 and not queue_mode:
        footer += "  ·  ▶ = now playing  ·  🟢 = current ep button"
    e.set_footer(text=footer)
    return e


_SeasonContext = Optional[Tuple[List[SeasonEntry], List[Path]]]


class EpisodeBrowserView(View):
    def __init__(
        self,
        show_name: str,
        episodes: List[Path],
        page: int = 0,
        season_context: _SeasonContext = None,
        queue_mode: bool = False,
    ) -> None:
        super().__init__(timeout=120)
        self.show_name      = show_name
        self.episodes       = episodes
        self.page           = page
        self.season_context = season_context
        self.queue_mode     = queue_mode

        start      = page * EPISODES_PER_PAGE
        end        = min(start + EPISODES_PER_PAGE, len(episodes))
        current_ep = tv.get_current_ep_index() if tv.current_show == show_name else -1

        for i, ep in enumerate(episodes[start:end]):
            abs_i = start + i
            btn = Button(
                label=f"{abs_i + 1}. {ep.stem[:20]}",
                style=discord.ButtonStyle.success if (abs_i == current_ep and not queue_mode)
                      else discord.ButtonStyle.secondary,
                row=i // 5,
            )
            btn.callback = self._make_ep_cb(abs_i)
            self.add_item(btn)

        back_label = "🔙 Seasons" if season_context else "🔙 Shows"
        back = Button(label=back_label, style=discord.ButtonStyle.primary, row=4)
        back.callback = self._back
        self.add_item(back)

        if page > 0:
            b = Button(label="◀ Prev", style=discord.ButtonStyle.secondary, row=4)
            b.callback = self._make_page_cb(page - 1)
            self.add_item(b)
        if end < len(episodes):
            b = Button(label="Next ▶", style=discord.ButtonStyle.secondary, row=4)
            b.callback = self._make_page_cb(page + 1)
            self.add_item(b)

    def _make_ep_cb(self, index: int):
        async def cb(inter: discord.Interaction) -> None:
            ep_name = self.episodes[index].stem

            if self.queue_mode:
                add_to_queue(self.show_name, index, ep_name, inter.user.display_name)
                await inter.response.edit_message(
                    embed=discord.Embed(
                        title="📑  Added to Queue",
                        description=(
                            f"**{self.show_name}**\n"
                            f"**{ep_name}**\n"
                            f"Episode {index + 1} of {len(self.episodes)}\n\n"
                            f"Queue now has **{len(play_queue)}** item(s).\n"
                            f"It will load automatically when the current episode ends."
                        ),
                        color=0x57f287,
                    ).set_footer(text="You can close this menu or browse to add more."),
                    view=None,
                    attachments=[],
                )
                channel = await get_tv_channel()
                await repost_panel(channel)

            else:
                async with player_lock:
                    tv.shuffle_mode = SHUFFLE_OFF
                    tv.load_show(self.show_name, self.episodes, start_index=index)
                log_history(self.show_name, ep_name, index, "selected",
                            user=inter.user.display_name)
                await inter.response.edit_message(
                    embed=discord.Embed(
                        title="▶  Now Playing",
                        description=(
                            f"**{self.show_name}**\n"
                            f"**{ep_name}**\n"
                            f"Episode {index + 1} of {len(self.episodes)}"
                        ),
                        color=0x57f287,
                    ).set_footer(text="You can close this menu. The control panel has updated."),
                    view=None,
                    attachments=[],
                )
                channel = await get_tv_channel()
                await repost_panel(channel)
        return cb

    def _make_page_cb(self, new_page: int):
        async def cb(inter: discord.Interaction) -> None:
            art   = find_show_art(self.show_name)
            embed = episode_browser_embed(self.show_name, self.episodes, new_page,
                                          queue_mode=self.queue_mode)
            view  = EpisodeBrowserView(
                self.show_name, self.episodes, new_page,
                season_context=self.season_context,
                queue_mode=self.queue_mode,
            )
            if art:
                f = discord.File(str(art), filename="poster.jpg")
                embed.set_thumbnail(url="attachment://poster.jpg")
                await inter.response.edit_message(embed=embed, view=view, attachments=[f])
            else:
                await inter.response.edit_message(embed=embed, view=view, attachments=[])
        return cb

    async def _back(self, inter: discord.Interaction) -> None:
        if self.season_context:
            seasons, root_episodes = self.season_context
            art   = find_show_art(self.show_name)
            embed = season_browser_embed(self.show_name, seasons, root_episodes,
                                         queue_mode=self.queue_mode)
            view  = SeasonBrowserView(self.show_name, seasons, root_episodes,
                                      queue_mode=self.queue_mode)
            if art:
                f = discord.File(str(art), filename="poster.jpg")
                embed.set_thumbnail(url="attachment://poster.jpg")
                await inter.response.edit_message(embed=embed, view=view, attachments=[f])
            else:
                await inter.response.edit_message(embed=embed, view=view, attachments=[])
        else:
            shows = get_shows()
            await inter.response.edit_message(
                embed=show_browser_embed(shows, 0, queue_mode=self.queue_mode),
                view=ShowBrowserView(shows, 0, queue_mode=self.queue_mode),
                attachments=[],
            )


# ─────────────────────────── BOT EVENTS ────────────────────────────────────

@bot.event
async def on_ready() -> None:
    global _ready_called, _watchdog_task

    if _ready_called:
        log.warning("on_ready fired again (reconnect) — skipping re-init")
        return
    _ready_called = True

    # Give TVPlayer access to the running loop so VLC event callbacks can
    # safely schedule coroutines from VLC's internal thread.
    tv._loop = asyncio.get_running_loop()

    bot.add_view(MainControlView())
    load_shows_cache()
    load_queue()
    _watchdog_task = bot.loop.create_task(playback_watchdog())
    log.info("Logged in as %s", bot.user)

    state = load_state()
    if state.get("show") and state["show"] in shows_cache:
        episodes   = shows_cache[state["show"]]
        saved_idx  = state["episode"]
        saved_stem = state.get("episode_stem", "")
        saved_pos  = state.get("position_ms", 0)
        vol        = state["volume"]
        smode      = state["shuffle_mode"]

        ep_idx = saved_idx
        if saved_stem:
            matched = next(
                (i for i, ep in enumerate(episodes) if ep.stem == saved_stem), None
            )
            if matched is not None:
                ep_idx = matched
            else:
                ep_idx = min(saved_idx, len(episodes) - 1)
                log.warning(
                    "Saved episode '%s' not found in '%s'; falling back to index %d",
                    saved_stem, state["show"], ep_idx,
                )
        else:
            ep_idx = min(saved_idx, len(episodes) - 1)

        log.info(
            "Restoring: %s ep %d ('%s') vol %d shuffle %s pos %s",
            state["show"], ep_idx + 1, episodes[ep_idx].stem,
            vol, smode, format_ms(saved_pos),
        )
        tv.shuffle_mode = smode
        tv.load_show(state["show"], episodes, start_index=ep_idx)
        log_history(state["show"], episodes[ep_idx].stem, ep_idx, "restore", user="Bot Restart")
        tv.set_volume(vol)
        if saved_pos >= POSITION_MIN_RESTORE_MS:
            tv.restore_position(saved_pos)

    try:
        channel = await get_tv_channel()
    except Exception:
        log.error("Could not find TV channel ID %d", TV_CHANNEL_ID)
        return

    # Purge any leftover panels from previous sessions, then post a fresh one.
    await cleanup_old_panels(channel)
    await repost_panel(channel)
    log.info("Control panel posted in #%s", channel.name)


@bot.event
async def on_message(message: discord.Message) -> None:
    """
    Re-anchor the panel whenever anyone else sends a message in the TV channel
    so the buttons always stay at the very bottom.

    Bot messages are skipped to avoid an infinite loop — our own repost, error
    notifications, and suggestion posts would otherwise trigger another repost.
    """
    if message.channel.id != TV_CHANNEL_ID:
        return
    if message.author.id == bot.user.id:
        return   # Ignore our own messages.
    if panel_message is None:
        return
    log.info("User message in TV channel — re-anchoring panel to bottom")
    try:
        channel = await get_tv_channel()
        await repost_panel(channel)
    except Exception as e:
        log.error("Failed to repost panel after user message: %s", e)


@bot.event
async def on_message_delete(message: discord.Message) -> None:
    """
    If the panel message was deleted externally (mod purge, manual delete, etc.)
    repost it immediately so the channel is never left without controls.
    The watchdog will also catch it within 5 seconds as a secondary safety net.
    """
    global panel_message
    if panel_message and message.id == panel_message.id:
        panel_message = None
        log.info("Panel deleted externally — reposting immediately")
        try:
            channel = await get_tv_channel()
            await repost_panel(channel)
        except Exception as e:
            log.error("Failed to repost panel after external delete: %s", e)


# ───────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not BOT_TOKEN:
        log.error("Missing TV_BOT_TOKEN environment variable!")
    else:
        bot.run(BOT_TOKEN)