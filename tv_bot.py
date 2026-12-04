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
# Discord only supports rows 0-4. Row 4 is reserved for Prev/Next nav buttons,
# so show buttons may only occupy rows 0-3 → max 20 per page.
SHOWS_PER_PAGE    = 20
STATE_FILE        = "tv_state.json"

WATCHDOG_INTERVAL        = 5      # seconds between VLC state polls
FULLSCREEN_DELAY         = 1.5    # seconds before setting fullscreen
PANEL_REFRESH_DELAY      = 0.5    # seconds after skip/prev before reading state
PROGRESS_BAR_SIZE        = 14     # characters in progress bar
SEEK_SECONDS             = 10     # seconds to jump forward/back
POSITION_SAVE_THRESHOLD  = 10_000 # ms of change before watchdog writes state
POSITION_MIN_RESTORE_MS  = 5_000  # don't bother restoring positions < 5 s
POSITION_END_MARGIN_MS   = 10_000 # don't restore if within 10 s of episode end
NAV_GUARD_SECONDS = 6

PANEL_EMBED_TITLE_PREFIX = "📺"

SHUFFLE_OFF      = "off"
SHUFFLE_EPISODES = "episodes"   # random show + random episode each time
SHUFFLE_SHOWS    = "shows"      # stay in current show, random episode; on end → new random show
VALID_SHUFFLE_MODES = {SHUFFLE_OFF, SHUFFLE_EPISODES, SHUFFLE_SHOWS}

ARTWORK_NAMES = [
    "poster.jpg", "poster.png", "folder.jpg", "folder.png",
    "banner.jpg", "banner.png", "fanart.jpg", "fanart.png",
    "show.jpg",   "show.png",
]

IGNORED_EXTENSIONS = {
    # Subtitles — never played (VLC is also configured to disable subs globally)
    '.srt', '.sub', '.ass', '.ssa', '.vtt', '.idx', '.sup',
    '.pgs', '.usf', '.smi', '.mpl', '.dks',
    # Metadata / artwork
    '.nfo', '.xml', '.txt', '.jpg', '.jpeg', '.png', '.gif',
    '.tbn', '.webp', '.bmp', '.ico',
    # System / checksum
    '.db', '.ini', '.sfv', '.md5', '.nzb', '.tmp',
}

# ─────────────────────────── NATURAL SORT ──────────────────────────────────

def _natural_key(name: str) -> list:
    """
    Sort key that handles embedded integers naturally so that
    'Season 2' sorts before 'Season 10', etc.
    """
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


# ─────────────────────────── PERSISTENCE ───────────────────────────────────

def save_state(player: "TVPlayer") -> None:
    pos_ms = max(0, player.get_time_ms())
    state = {
        "show":          player.current_show,
        "episode":       player.current_index,
        # Store filename stem so restore can match by name, not just index,
        # surviving file additions/reorders between sessions.
        "episode_stem":  player.get_current_ep_name() or "",
        "volume":        player.get_volume(),
        "shuffle_mode":  player.shuffle_mode,
        # Save position so we can resume mid-episode after a restart.
        "position_ms":   pos_ms,
    }
    # Track what we last saved so the watchdog can debounce.
    player._last_saved_position_ms = pos_ms
    # Atomic write: temp file → os.replace() so a crash never corrupts state.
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


# ─────────────────────────── EPISODE COLLECTION ────────────────────────────

def collect_episodes(show_folder: Path) -> List[Path]:
    """
    Collect all video files from a show folder in correct watch order.

    Handles three layouts transparently:
      • Flat       – all episodes directly in show_folder/
      • Seasons    – show_folder/Season 1/ep.mkv, show_folder/Season 2/...
      • Mixed      – some files at root plus season subfolders (root files first)

    Root-level video files come first (naturally sorted by filename).
    Season subfolders are then walked in natural order; within each subfolder
    files are sorted by their path relative to that subfolder (handles Disc 1/,
    Disc 2/ sub-subfolders correctly).

    Logs a one-per-extension warning for any unrecognised file types found,
    so unexpected files are surfaced without flooding the log.
    """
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

    # ── 1. Root-level video files ──────────────────────────────────────────
    root_videos = []
    for item in show_folder.iterdir():
        if item.is_file():
            if item.suffix.lower() in VIDEO_EXTENSIONS:
                root_videos.append(item)
            else:
                _check(item)
    result.extend(sorted(root_videos, key=lambda p: _natural_key(p.name)))

    # ── 2. Subfolders (season/disc folders) in natural order ───────────────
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
        # Sort by the relative path so Disc 1/ comes before Disc 2/ etc.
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

# SeasonEntry = (folder_display_name, [episode_paths])
SeasonEntry = Tuple[str, List[Path]]


def get_show_seasons(show_name: str) -> Tuple[List[SeasonEntry], List[Path]]:
    """
    Inspect a show folder and split its cached episodes into:
      - seasons: list of (folder_name, episodes) for each direct subfolder
                 that contains at least one video.
      - root_episodes: episodes sitting directly in the show root (no subfolder).

    Returns ([], all_episodes) for flat shows so callers can skip the season layer.
    """
    episodes    = shows_cache.get(show_name, [])
    show_folder = Path(TV_SHOWS_PATH) / show_name

    # Episodes whose immediate parent is the show root (flat layout).
    root_episodes = [ep for ep in episodes if ep.parent == show_folder]

    # Direct subfolders, natural-sorted.
    try:
        subfolders = sorted(
            (d for d in show_folder.iterdir() if d.is_dir()),
            key=lambda d: _natural_key(d.name),
        )
    except OSError:
        return [], episodes

    seasons: List[SeasonEntry] = []
    for sub in subfolders:
        # All episodes that live anywhere inside this subfolder.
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
            # Subtitles disabled globally — never show them under any circumstance.
            "--no-sub-autodetect-file",
            "--no-spu",
        )
        self.player      = self.instance.media_player_new()
        self.list_player = self.instance.media_list_player_new()
        self.list_player.set_media_player(self.player)

        self.current_show:  Optional[str]          = None
        self.episodes:      List[Path]              = []
        self.current_index: int                     = 0
        self.shuffle_mode:  str                     = SHUFFLE_OFF
        self.shuffle_last:  Optional[str]           = None
        self.last_error:    Optional[str]           = None

        self._fullscreen_task: Optional[asyncio.Task] = None

        # Timestamp of the last manual navigation (play_index / load_show).
        # The watchdog checks this to avoid treating the brief vlc.State.Ended
        # flash that occurs during episode transitions as a real end-of-show.
        self._last_nav_time: float = 0.0

        # Last position (ms) written to disk. Lets the watchdog skip a save
        # when the user hasn't moved far enough to justify a disk write.
        self._last_saved_position_ms: int = -1

    # ── Internal ───────────────────────────────────────────────────────────

    def _set_fullscreen(self) -> None:
        """Schedule fullscreen, cancelling any pending prior task first."""
        if self._fullscreen_task and not self._fullscreen_task.done():
            self._fullscreen_task.cancel()

        async def _do() -> None:
            await asyncio.sleep(FULLSCREEN_DELAY)
            self.player.set_fullscreen(True)

        self._fullscreen_task = asyncio.create_task(_do())

    def _stamp_nav(self) -> None:
        """Record the current wall-clock time as the most recent navigation."""
        self._last_nav_time = time.monotonic()

    def nav_guard_active(self) -> bool:
        """
        Return True if we are within NAV_GUARD_SECONDS of the last manual
        navigation. The watchdog uses this to skip end-of-show handling while
        VLC is mid-transition between episodes.
        """
        return (time.monotonic() - self._last_nav_time) < NAV_GUARD_SECONDS

    # ── Core playback ──────────────────────────────────────────────────────

    def play_index(self, index: int) -> None:
        """
        Single source of truth for jumping to an episode.
        Clears any lingering error, updates index and VLC together,
        and stamps the navigation guard so the watchdog won't misfire.
        """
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
        self.last_error = None
        try:
            media_list = self.instance.media_list_new()
            for ep in episodes:
                media = self.instance.media_new(str(ep))
                media.add_option(":avcodec-hw=none")
                media.add_option(":no-avcodec-dr")
                # Subtitle disable per-media as a second layer of defence.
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
        """
        Seek to a previously saved mid-episode position after VLC has had
        time to open and buffer the file.  Polls every 0.5 s (up to 5 s)
        waiting for VLC to report a valid duration before seeking.
        Does nothing if the position is trivially small or near the end.
        """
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
                        log.info(
                            "Saved position %s is near episode end — starting from beginning",
                            format_ms(position_ms),
                        )
                    return
            log.warning("Could not restore position — episode did not report duration in time")

        asyncio.create_task(_do())

    def next_episode(self) -> None:
        """Advance one episode, wrapping back to ep 1 at the end of the show."""
        if not self.episodes:
            return
        if self.current_index < len(self.episodes) - 1:
            self.play_index(self.current_index + 1)
        else:
            log.info("End of show — wrapping to ep 1")
            self.play_index(0)

    def prev_episode(self) -> None:
        """Go back one episode. Clamps at ep 1 (no wrap-around going backwards)."""
        if self.current_index > 0:
            self.play_index(self.current_index - 1)

    def toggle_pause(self) -> None:
        self.player.pause()
        log.info("Playback toggled — now %s", "paused" if self.is_paused() else "playing")
        save_state(self)

    def seek_relative(self, seconds: int) -> None:
        """Jump forward or backward by `seconds`. Clamps to valid range."""
        cur = self.player.get_time()
        dur = self.player.get_length()
        if cur < 0 or dur <= 0:
            return
        new_ms = max(0, min(dur - 1000, cur + seconds * 1000))
        self.player.set_time(new_ms)

    def set_volume(self, pct: int) -> None:
        """Set volume. Only writes to disk if the value actually changed."""
        clamped = max(0, min(100, pct))
        old     = self.get_volume()
        self.player.audio_set_volume(clamped)
        # Debounce: avoid a disk write when the user is already at min/max
        # or spam-clicks the same level.
        if clamped != old:
            save_state(self)

    # ── Getters ────────────────────────────────────────────────────────────

    def get_volume(self) -> int:
        # audio_get_volume() returns -1 before audio is initialised.
        # Return a safe default so -1 never propagates to save_state.
        vol = self.player.audio_get_volume()
        return vol if vol >= 0 else 70

    def get_state(self):
        return self.list_player.get_state()

    def is_paused(self) -> bool:
        # Read from VLC directly — avoids drift if VLC pauses itself internally.
        return self.player.get_state() == vlc.State.Paused

    def get_current_ep_index(self) -> int:
        return self.current_index

    def get_current_ep_name(self) -> Optional[str]:
        if not self.episodes or self.current_index >= len(self.episodes):
            return None
        return self.episodes[self.current_index].stem   # no file extension

    def get_time_ms(self) -> int:
        return self.player.get_time()

    def get_length_ms(self) -> int:
        return self.player.get_length()

    # ── Shuffle ────────────────────────────────────────────────────────────

    def pick_shuffle_show(self) -> Optional[str]:
        """Pick a random show, avoiding the last one played if possible."""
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
        """Return a random episode index within the current show's episode list."""
        if not self.episodes:
            return 0
        return random.randint(0, len(self.episodes) - 1)


tv = TVPlayer()

# ─────────────────────────── BOT SETUP ─────────────────────────────────────

intents = discord.Intents.default()
intents.messages = True          # needed for on_message
bot = discord.Client(intents=intents)

panel_message:  Optional[discord.Message] = None
_ready_called:  bool                       = False
_watchdog_task                             = None

# Single cached MainControlView instance.  Reused by update_panel (watchdog)
# so we never allocate a fresh view object on every 3-second refresh.
# Replaced with a new instance only when repost_panel creates a new message.
_panel_view: Optional["MainControlView"] = None

# Prevents repost_panel re-entrancy (the on_message_delete handler firing
# while repost_panel is already mid-execution).
repost_lock = asyncio.Lock()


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
    Delete the existing panel (if any) and post a fresh one at the bottom.

    panel_message is nulled out BEFORE the delete so that the on_message_delete
    handler sees None and does not trigger a second repost_panel call.
    The repost_lock ensures only one repost runs at a time even if multiple
    coroutines race here simultaneously.
    A new _panel_view is created here; update_panel reuses it on every tick.
    """
    global panel_message, _panel_view
    async with repost_lock:
        old = panel_message
        panel_message = None          # clear first — blocks on_message_delete re-entry
        if old:
            try:
                await old.delete()
            except (discord.NotFound, discord.Forbidden):
                pass
        _panel_view   = MainControlView()
        panel_message = await channel.send(
            embed=build_embed(), view=_panel_view.sync_state()
        )


async def update_panel() -> None:
    """
    Edit the panel embed in place (no delete/repost).  Used by the watchdog.
    Reuses the cached _panel_view so no new View object is allocated per tick.
    """
    global panel_message, _panel_view
    if not panel_message:
        return
    if _panel_view is None:
        _panel_view = MainControlView()
    try:
        await panel_message.edit(
            embed=build_embed(), view=_panel_view.sync_state()
        )
    except discord.NotFound:
        # Panel was deleted externally — on_message_delete will repost it.
        panel_message = None
        _panel_view   = None
    except discord.HTTPException as e:
        # Catches rate-limits, Forbidden, and server errors so they never
        # propagate into and kill the watchdog task.
        log.warning("update_panel HTTP error (will retry next cycle): %s", e)


# ─────────────────────────── WATCHDOG TASK ─────────────────────────────────

async def playback_watchdog() -> None:
    prev_state = None
    while True:
        await asyncio.sleep(WATCHDOG_INTERVAL)

        # Wrap the entire body so any unexpected exception is logged and
        # swallowed rather than permanently killing the task.
        try:
            if not tv.current_show:
                prev_state = None
                continue

            state = tv.get_state()

            # ── VLC error on current file ──────────────────────────────────
            if state == vlc.State.Error:
                if tv.last_error is None:
                    ep_name = tv.get_current_ep_name() or "unknown file"
                    tv.last_error = f"VLC error on: {ep_name}"
                    log.error("[Watchdog] VLC error — %s", ep_name)
                prev_state = state
                await update_panel()
                continue

            # ── End-of-episode handling (guarded against nav transitions) ──
            #
            # nav_guard_active() is True for NAV_GUARD_SECONDS after any
            # play_index / load_show call, suppressing the brief Ended flash
            # that occurs while VLC swaps tracks (the root cause of the
            # "Prev Episode jumps to ep 1" bug).
            #
            if state == vlc.State.Ended and not tv.nav_guard_active():

                if tv.shuffle_mode == SHUFFLE_EPISODES:
                    async with player_lock:
                        show_name = tv.pick_shuffle_show()
                        if show_name:
                            episodes = get_shows()[show_name]
                            ep_index = random.randint(0, len(episodes) - 1)
                            tv.load_show(show_name, episodes, start_index=ep_index)
                            log.info("[Shuffle:Eps] → %s ep %d", show_name, ep_index + 1)

                elif tv.shuffle_mode == SHUFFLE_SHOWS:
                    if prev_state != vlc.State.Ended:
                        async with player_lock:
                            show_name = tv.pick_shuffle_show()
                            if show_name:
                                episodes = get_shows()[show_name]
                                ep_index = random.randint(0, len(episodes) - 1)
                                tv.load_show(show_name, episodes, start_index=ep_index)
                                log.info("[Shuffle:Show] → new show %s ep %d",
                                         show_name, ep_index + 1)

                else:
                    if prev_state != vlc.State.Ended:
                        shows = get_shows()
                        if tv.current_show in shows:
                            log.info("[Watchdog] %s finished — restarting from ep 1",
                                     tv.current_show)
                            async with player_lock:
                                tv.load_show(tv.current_show, shows[tv.current_show],
                                             start_index=0)

            prev_state = state

            # ── Debounced position save ────────────────────────────────────
            # Save state only when playback position has moved by more than
            # POSITION_SAVE_THRESHOLD ms since the last write.  This replaces
            # the old behaviour of saving on every single button press.
            cur_pos = tv.get_time_ms()
            if (cur_pos > 0
                    and abs(cur_pos - tv._last_saved_position_ms) > POSITION_SAVE_THRESHOLD):
                save_state(tv)

            # Refresh embed + view labels every watchdog tick.
            await update_panel()

        except Exception as e:
            log.error("[Watchdog] Unhandled exception (loop continues): %s", e, exc_info=True)


# ─────────────────────────── MAIN CONTROL VIEW ─────────────────────────────

class MainControlView(View):
    """
    Row 0: ⏮ Prev Ep | ◀10s | ⏸/▶ Pause | 10s▶ | ⏭ Skip Ep
    Row 1: 🔉 Vol - | 🔊 Vol +
    Row 2: 📺 Pick/Switch Show | 🔀 Shuffle (cycles) | 🔄 Refresh Library
    """
    def __init__(self) -> None:
        super().__init__(timeout=None)

    def sync_state(self) -> "MainControlView":
        """
        Update button labels/styles to reflect current tv state.
        Returns self so callers can do view=some_view.sync_state() inline.
        Mutates the existing object — no new View allocation needed.
        """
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

        return self

    # ── Row 0: Episode + seek controls ────────────────────────────────────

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
                    log.info("[Skip/Shuffle:Eps] → %s ep %d", show_name, ep_index + 1)

        elif tv.shuffle_mode == SHUFFLE_SHOWS:
            async with player_lock:
                ep_index = tv.pick_random_episode_in_current_show()
                tv.play_index(ep_index)
                log.info("[Skip/Shuffle:Show] → ep %d in %s", ep_index + 1, tv.current_show)

        else:
            async with player_lock:
                tv.next_episode()
            await asyncio.sleep(PANEL_REFRESH_DELAY)

        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    # ── Row 1: Volume ──────────────────────────────────────────────────────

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

    # ── Row 2: Show / shuffle / refresh ───────────────────────────────────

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
        # Cycles: OFF → Episodes (random show+ep) → In Show (random ep) → OFF
        if tv.shuffle_mode == SHUFFLE_OFF:
            tv.shuffle_mode = SHUFFLE_EPISODES
            log.info("Shuffle → Episodes (random show + ep on skip/end)")
        elif tv.shuffle_mode == SHUFFLE_EPISODES:
            tv.shuffle_mode = SHUFFLE_SHOWS
            log.info("Shuffle → In Show (random ep in current show on skip)")
        else:
            tv.shuffle_mode = SHUFFLE_OFF
            log.info("Shuffle → OFF")
        save_state(tv)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(label="🔄  Refresh Library", style=discord.ButtonStyle.secondary,
                       custom_id="tv_refresh", row=2)
    async def refresh_library(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.defer(ephemeral=True)
        old_show = tv.current_show
        load_shows_cache()
        shows = get_shows()

        if old_show:
            if old_show not in shows:
                tv.last_error = f"'{old_show}' not found in library after refresh."
                log.warning("Current show '%s' missing after library refresh", old_show)
                channel = await get_tv_channel()
                await repost_panel(channel)
                await inter.edit_original_response(
                    content=f"⚠️ Library refreshed, but **{old_show}** is no longer found."
                )
            else:
                tv.episodes      = shows[old_show]
                tv.current_index = min(tv.current_index, len(tv.episodes) - 1)
                channel = await get_tv_channel()
                await repost_panel(channel)
                await inter.edit_original_response(
                    content=f"✅ Library refreshed — {library_stats()}"
                )
        else:
            channel = await get_tv_channel()
            await repost_panel(channel)
            await inter.edit_original_response(
                content=f"✅ Library refreshed — {library_stats()}"
            )


# ─────────────────────────── SHOW BROWSER ──────────────────────────────────

def show_browser_embed(shows: Dict[str, List[Path]], page: int) -> discord.Embed:
    names    = list(shows.keys())
    total_pg = max(1, (len(names) + SHOWS_PER_PAGE - 1) // SHOWS_PER_PAGE)
    return discord.Embed(
        title=f"📺  Pick a Show  ·  Page {page + 1} of {total_pg}",
        description="Click a show to browse its episodes.\n🟢 = currently playing",
        color=0x57f287,
    )


class ShowBrowserView(View):
    def __init__(self, shows: Dict[str, List[Path]], page: int = 0) -> None:
        super().__init__(timeout=120)
        self.shows = shows
        self.page  = page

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
            # Guard against the show disappearing due to a concurrent Refresh.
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
                    view=None,
                    attachments=[],
                )
                return

            seasons, root_episodes = get_show_seasons(show_name)
            art = find_show_art(show_name)

            # If the show has season subfolders, show the season picker first.
            # Otherwise go straight to the flat episode list.
            if seasons:
                embed = season_browser_embed(show_name, seasons, root_episodes)
                view  = SeasonBrowserView(show_name, seasons, root_episodes)
            else:
                episodes = shows[show_name]
                embed    = episode_browser_embed(show_name, episodes, 0)
                view     = EpisodeBrowserView(show_name, episodes, 0)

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
                embed=show_browser_embed(shows, new_page),
                view=ShowBrowserView(shows, new_page),
                attachments=[],
            )
        return cb


# ─────────────────────────── SEASON BROWSER ────────────────────────────────

def season_browser_embed(
    show_name: str,
    seasons: List[SeasonEntry],
    root_episodes: List[Path],
) -> discord.Embed:
    lines = []
    if root_episodes:
        lines.append(f"📄 **Loose Episodes** — {len(root_episodes)} ep")
    for folder_name, eps in seasons:
        lines.append(f"📁 **{folder_name}** — {len(eps)} ep")

    return discord.Embed(
        title=f"📺  {show_name}  ·  Select Season",
        description="\n".join(lines),
        color=0x5865f2,
    ).set_footer(text="Click a season to see its episodes")


class SeasonBrowserView(View):
    """
    Displayed when a show has season subfolders.
    One button per season (+ optional Loose Episodes button if root files exist).
    Max ~23 seasons before we'd need pagination — uncommon enough to skip for now.
    """
    def __init__(
        self,
        show_name: str,
        seasons: List[SeasonEntry],
        root_episodes: List[Path],
    ) -> None:
        super().__init__(timeout=120)
        self.show_name     = show_name
        self.seasons       = seasons
        self.root_episodes = root_episodes

        # Build the item list: loose episodes first, then seasons.
        items: List[Tuple[str, List[Path]]] = []
        if root_episodes:
            items.append(("📄 Loose Episodes", root_episodes))
        for folder_name, eps in seasons:
            items.append((f"📁 {folder_name}", eps))

        for i, (label, eps) in enumerate(items):
            row = i // 5
            if row > 3:
                # Safety cap — row 4 is reserved for the Back button.
                break
            btn = Button(
                label=label[:40],
                style=discord.ButtonStyle.primary,
                row=row,
            )
            btn.callback = self._make_season_cb(eps)
            self.add_item(btn)

        back = Button(label="🔙 Shows", style=discord.ButtonStyle.secondary, row=4)
        back.callback = self._back_to_shows
        self.add_item(back)

    def _make_season_cb(self, episodes: List[Path]):
        # Capture seasons/root_episodes for EpisodeBrowserView back navigation.
        seasons       = self.seasons
        root_episodes = self.root_episodes
        show_name     = self.show_name

        async def cb(inter: discord.Interaction) -> None:
            art   = find_show_art(show_name)
            embed = episode_browser_embed(show_name, episodes, 0)
            view  = EpisodeBrowserView(
                show_name, episodes, 0,
                season_context=(seasons, root_episodes),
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
            embed=show_browser_embed(shows, 0),
            view=ShowBrowserView(shows, 0),
            attachments=[],
        )


# ─────────────────────────── EPISODE BROWSER ───────────────────────────────

def episode_browser_embed(show_name: str, episodes: List[Path], page: int) -> discord.Embed:
    total_pg   = max(1, (len(episodes) + EPISODES_PER_PAGE - 1) // EPISODES_PER_PAGE)
    start      = page * EPISODES_PER_PAGE
    end        = min(start + EPISODES_PER_PAGE, len(episodes))
    current_ep = tv.get_current_ep_index() if tv.current_show == show_name else -1

    lines = []
    for i, ep in enumerate(episodes[start:end]):
        abs_i  = start + i
        marker = "▶ " if abs_i == current_ep else "   "
        lines.append(f"`{abs_i + 1:>3}.`{marker}{ep.stem[:63]}")

    e = discord.Embed(
        title=f"📺  {show_name}  ·  Page {page + 1} of {total_pg}",
        description="\n".join(lines),
        color=0x5865f2,
    )
    footer = f"{len(episodes)} episodes total — click to play"
    if current_ep >= 0:
        footer += "  ·  ▶ = now playing  ·  🟢 = current ep button"
    e.set_footer(text=footer)
    return e


# Optional[Tuple[seasons, root_episodes]] — set when entering from SeasonBrowserView.
_SeasonContext = Optional[Tuple[List[SeasonEntry], List[Path]]]


class EpisodeBrowserView(View):
    def __init__(
        self,
        show_name: str,
        episodes: List[Path],
        page: int = 0,
        season_context: _SeasonContext = None,
    ) -> None:
        super().__init__(timeout=120)
        self.show_name      = show_name
        self.episodes       = episodes
        self.page           = page
        # If set, the back button returns to the season picker instead of the show list.
        self.season_context = season_context

        start      = page * EPISODES_PER_PAGE
        end        = min(start + EPISODES_PER_PAGE, len(episodes))
        current_ep = tv.get_current_ep_index() if tv.current_show == show_name else -1

        for i, ep in enumerate(episodes[start:end]):
            abs_i = start + i
            btn = Button(
                label=f"{abs_i + 1}. {ep.stem[:20]}",
                style=discord.ButtonStyle.success if abs_i == current_ep
                      else discord.ButtonStyle.secondary,
                row=i // 5,
            )
            btn.callback = self._make_ep_cb(abs_i)
            self.add_item(btn)

        # Back button label depends on where we came from.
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
            async with player_lock:
                tv.shuffle_mode = SHUFFLE_OFF
                tv.load_show(self.show_name, self.episodes, start_index=index)
            ep_name = self.episodes[index].stem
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
            embed = episode_browser_embed(self.show_name, self.episodes, new_page)
            view  = EpisodeBrowserView(
                self.show_name, self.episodes, new_page,
                season_context=self.season_context,
            )
            if art:
                f = discord.File(str(art), filename="poster.jpg")
                embed.set_thumbnail(url="attachment://poster.jpg")
                await inter.response.edit_message(embed=embed, view=view, attachments=[f])
            else:
                await inter.response.edit_message(embed=embed, view=view, attachments=[])
        return cb

    async def _back(self, inter: discord.Interaction) -> None:
        """
        Go back to the season picker (if we came from one) or the show list.
        """
        if self.season_context:
            seasons, root_episodes = self.season_context
            art   = find_show_art(self.show_name)
            embed = season_browser_embed(self.show_name, seasons, root_episodes)
            view  = SeasonBrowserView(self.show_name, seasons, root_episodes)
            if art:
                f = discord.File(str(art), filename="poster.jpg")
                embed.set_thumbnail(url="attachment://poster.jpg")
                await inter.response.edit_message(embed=embed, view=view, attachments=[f])
            else:
                await inter.response.edit_message(embed=embed, view=view, attachments=[])
        else:
            shows = get_shows()
            await inter.response.edit_message(
                embed=show_browser_embed(shows, 0),
                view=ShowBrowserView(shows, 0),
                attachments=[],
            )


# ─────────────────────────── STARTUP CLEANUP ───────────────────────────────

async def cleanup_old_panels(channel) -> None:
    deleted = 0
    async for msg in channel.history(limit=50):
        if msg.author.id != bot.user.id:
            continue
        if msg.embeds and msg.embeds[0].title and \
                msg.embeds[0].title.startswith(PANEL_EMBED_TITLE_PREFIX):
            try:
                await msg.delete()
                deleted += 1
            except (discord.Forbidden, discord.NotFound):
                pass
    if deleted:
        log.info("Cleaned up %d old panel message(s)", deleted)


# ─────────────────────────── BOT EVENTS ────────────────────────────────────

@bot.event
async def on_ready() -> None:
    global _ready_called, _watchdog_task

    if _ready_called:
        log.warning("on_ready fired again (reconnect) — skipping re-init")
        return
    _ready_called = True

    bot.add_view(MainControlView())
    load_shows_cache()
    _watchdog_task = bot.loop.create_task(playback_watchdog())
    log.info("Logged in as %s", bot.user)

    state = load_state()
    if state.get("show") and state["show"] in shows_cache:
        episodes    = shows_cache[state["show"]]
        saved_idx   = state["episode"]
        saved_stem  = state.get("episode_stem", "")
        saved_pos   = state.get("position_ms", 0)
        vol         = state["volume"]
        smode       = state["shuffle_mode"]

        # Validate episode by filename so a file list change between sessions
        # (reorder, renamed files, new episodes added at the start) doesn't
        # silently resume from the wrong episode.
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
                    "Saved episode '%s' not found in current list for '%s'; "
                    "falling back to index %d",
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
        tv.set_volume(vol)   # after load so it always sticks
        # Restore mid-episode position; restore_position polls until VLC is ready.
        if saved_pos >= POSITION_MIN_RESTORE_MS:
            tv.restore_position(saved_pos)

    try:
        channel = await get_tv_channel()
    except Exception:
        log.error("Could not find TV channel ID %d", TV_CHANNEL_ID)
        return

    await cleanup_old_panels(channel)
    await repost_panel(channel)
    log.info("Control panel posted in #%s", channel.name)


@bot.event
async def on_message(message: discord.Message) -> None:
    """
    Whenever anyone (other than the bot itself) sends a message in the TV
    channel, the panel is no longer the last message.  Delete and repost it
    so it stays pinned at the bottom of the conversation.
    """
    if message.channel.id != TV_CHANNEL_ID:
        return
    if message.author.id == bot.user.id:
        return  # ignore our own messages (panel posts, etc.)
    if panel_message is None:
        return  # nothing to re-anchor yet

    log.info("User message in TV channel — reposting panel to bottom")
    try:
        channel = await get_tv_channel()
        await repost_panel(channel)
    except Exception as e:
        log.error("Failed to repost panel after user message: %s", e)


@bot.event
async def on_message_delete(message: discord.Message) -> None:
    global panel_message
    # panel_message is None while repost_panel is mid-execution (it nulls it
    # before deleting), so this guard prevents the re-entry / duplicate panel bug.
    if panel_message and message.id == panel_message.id:
        panel_message = None
        log.info("Panel deleted externally — reposting")
        try:
            channel = await get_tv_channel()
            await repost_panel(channel)
        except Exception as e:
            log.error("Failed to repost panel: %s", e)


# ───────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not BOT_TOKEN:
        log.error("Missing TV_BOT_TOKEN environment variable!")
    else:
        bot.run(BOT_TOKEN)