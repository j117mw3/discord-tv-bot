import discord
from discord.ui import View, Button
import vlc
import asyncio
import random
import logging
import os
from pathlib import Path
from urllib.parse import unquote

# ─────────────────────────── LOGGING ───────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("tv_bot")

# ─────────────────────────── CONFIG ────────────────────────────────────────

TV_SHOWS_PATH = r"C:\Shows"            
BOT_TOKEN = os.getenv("TV_BOT_TOKEN", "")
GUILD_ID = int(os.getenv("TV_GUILD_ID") or "0")
TV_CHANNEL_ID = int(os.getenv("TV_CHANNEL_ID") or "0")
VIDEO_EXTENSIONS  = {'.mp4', '.mkv', '.avi', '.mov', '.m4v', '.wmv', '.flv'}
EPISODES_PER_PAGE = 20
SHOWS_PER_PAGE    = 20
WATCHDOG_INTERVAL  = 3    # seconds between VLC state polls
FULLSCREEN_DELAY   = 1.5  # seconds to wait before setting fullscreen (VLC window needs to open first)
PANEL_REFRESH_DELAY = 0.5 # seconds to wait after skip/prev before reading new state
PANEL_EMBED_TITLE_PREFIX = "📺"

# ─────────────────────────── SHOWS CACHE ───────────────────────────────────

shows_cache: dict = {}   # populated once on startup, never rescanned mid-session

def load_shows_cache():
    """Scan the library once and store in memory. Call on startup only."""
    global shows_cache
    base = Path(TV_SHOWS_PATH)
    if not base.exists():
        log.error("TV Shows path not found: %s", TV_SHOWS_PATH)
        shows_cache = {}
        return
    result = {}
    for folder in sorted(base.iterdir()):
        if folder.is_dir():
            episodes = sorted([
                f for f in folder.rglob("*")
                if f.suffix.lower() in VIDEO_EXTENSIONS
            ])
            if episodes:
                result[folder.name] = episodes
    shows_cache = result
    log.info("Library loaded — %d shows, %d total episodes",
             len(shows_cache), sum(len(v) for v in shows_cache.values()))
 
 
def get_shows() -> dict:
    """Return the in-memory show cache."""
    return shows_cache
 
 
# ─────────────────────────── VLC PLAYER ────────────────────────────────────
 
# Shared lock — prevents watchdog, button callbacks, and skip from
# stomping each other's VLC state simultaneously
player_lock = asyncio.Lock()
 
 
class TVPlayer:
    def __init__(self):
        self.instance = vlc.Instance(
            "--file-caching=3000",
            "--network-caching=3000",
            "--disc-caching=3000",
        )
        self.player      = self.instance.media_player_new()
        self.list_player = self.instance.media_list_player_new()
        self.list_player.set_media_player(self.player)
 
        self.current_show = None
        self.episodes     = []
        self.paused       = False
        self.shuffle_mode = False
        self.shuffle_last = None   # last show played, to avoid back-to-back repeats
 
    def _set_fullscreen(self):
        """Schedule fullscreen after FULLSCREEN_DELAY so the window is ready."""
        async def _do():
            await asyncio.sleep(FULLSCREEN_DELAY)
            self.player.set_fullscreen(True)
        asyncio.create_task(_do())
 
    def load_show(self, show_name, episodes, start_index=0):
        media_list = self.instance.media_list_new()
        for ep in episodes:
            media = self.instance.media_new(str(ep))
            media.add_option(":avcodec-hw=none")  # force software decode per-media
            media.add_option(":no-avcodec-dr")    # disable direct rendering
            media_list.add_media(media)
        self.list_player.set_media_list(media_list)
        self.current_show = show_name
        self.episodes     = episodes
        self.paused       = False
        self.list_player.play_item_at_index(start_index)
        self._set_fullscreen()
        log.info("Playing: %s — episode %d/%d", show_name, start_index + 1, len(episodes))
 
    def toggle_pause(self):
        self.player.pause()
        self.paused = not self.paused
        log.info("Playback %s", "paused" if self.paused else "resumed")
 
    def next_episode(self):
        self.list_player.next()
        self.paused = False
 
    def prev_episode(self):
        self.list_player.previous()
        self.paused = False
 
    def set_volume(self, pct: int):
        self.player.audio_set_volume(max(0, min(100, pct)))
 
    def get_volume(self) -> int:
        return self.player.audio_get_volume()
 
    def get_state(self):
        return self.list_player.get_state()
 
    def get_current_ep_name(self):
        media = self.player.get_media()
        if not media:
            return None
        try:
            mrl = media.get_mrl()
            return Path(unquote(mrl.replace("file:///", "").replace("file://", ""))).name
        except Exception:
            return None
 
    def get_current_ep_index(self) -> int:
        name = self.get_current_ep_name()
        if not name:
            return 0
        for i, ep in enumerate(self.episodes):
            if ep.name == name:
                return i
        return 0
 
    def pick_shuffle_show(self) -> str:
        """Pick a random show, never the same as the last one."""
        shows = get_shows()
        choices = [s for s in shows if s != self.shuffle_last]
        if not choices:
            choices = list(shows.keys())
        pick = random.choice(choices)
        self.shuffle_last = pick
        return pick
 
 
tv = TVPlayer()
 
 
# ─────────────────────────── BOT SETUP ─────────────────────────────────────
 
intents = discord.Intents.default()
bot = discord.Client(intents=intents)
 
panel_message  = None   # the one live control panel message
_ready_called  = False  # guard against on_ready firing more than once
_watchdog_task = None
 
 
# ─────────────────────────── EMBED BUILDER ─────────────────────────────────
 
def build_embed() -> discord.Embed:
    shuffle_tag = "  🔀 Shuffle ON" if tv.shuffle_mode else ""
 
    if not tv.current_show:
        e = discord.Embed(
            title=f"{PANEL_EMBED_TITLE_PREFIX}  TV Remote{shuffle_tag}",
            description="Nothing playing — click **📺 Pick Show** to get started!",
            color=0x2b2d31,
        )
        e.set_footer(text="Use the buttons below to browse shows and control playback.")
        return e
 
    ep_idx   = tv.get_current_ep_index()
    ep_total = len(tv.episodes)
    ep_name  = tv.get_current_ep_name() or "Unknown"
    vol      = tv.get_volume()
    status   = "⏸  Paused" if tv.paused else "▶  Playing"
    color    = 0xf0a500 if tv.paused else (0x57f287 if tv.shuffle_mode else 0x5865f2)
 
    e = discord.Embed(title=f"{PANEL_EMBED_TITLE_PREFIX}  {tv.current_show}{shuffle_tag}", color=color)
    e.add_field(name="Status",      value=status,                        inline=True)
    e.add_field(name="Episode",     value=f"{ep_idx + 1} of {ep_total}", inline=True)
    e.add_field(name="Volume",      value=f"🔊 {vol}%",                   inline=True)
    e.add_field(name="Now Playing", value=f"```{ep_name}```",             inline=False)
    e.set_footer(text="Panel always stays at the bottom of chat.")
    return e
 
 
# ─────────────────────────── PANEL HELPERS ─────────────────────────────────
 
async def get_tv_channel():
    """Return the TV channel, fetching from API if not in cache."""
    return bot.get_channel(TV_CHANNEL_ID) or await bot.fetch_channel(TV_CHANNEL_ID)
 
 
async def repost_panel(channel):
    """Delete old panel and post a fresh one at the bottom of the channel."""
    global panel_message
    if panel_message:
        try:
            await panel_message.delete()
        except discord.NotFound:
            pass
    panel_message = await channel.send(embed=build_embed(), view=build_main_view())
 
 
async def update_panel():
    """Edit the existing panel in place — no repost needed."""
    global panel_message
    if panel_message:
        try:
            await panel_message.edit(embed=build_embed(), view=build_main_view())
        except discord.NotFound:
            panel_message = None
 
 
# ─────────────────────────── WATCHDOG TASK ─────────────────────────────────
 
async def playback_watchdog():
    """
    Polls VLC state every WATCHDOG_INTERVAL seconds.
    Normal mode  — restarts the series from ep 1 when the playlist ends.
    Shuffle mode — picks a new random show + episode when current one ends.
    """
    prev_state = None
    while True:
        await asyncio.sleep(WATCHDOG_INTERVAL)
 
        if not tv.current_show:
            prev_state = None
            continue
 
        state = tv.get_state()
 
        if tv.shuffle_mode:
            if state == vlc.State.Ended:
                async with player_lock:
                    show_name = tv.pick_shuffle_show()
                    shows     = get_shows()
                    episodes  = shows[show_name]
                    ep_index  = random.randint(0, len(episodes) - 1)
                    tv.load_show(show_name, episodes, start_index=ep_index)
                log.info("[Shuffle watchdog] → %s ep %d", show_name, ep_index + 1)
                await update_panel()
        else:
            if state == vlc.State.Ended and prev_state != vlc.State.Ended:
                shows = get_shows()
                if tv.current_show in shows:
                    log.info("[Watchdog] %s finished — restarting from ep 1", tv.current_show)
                    async with player_lock:
                        tv.load_show(tv.current_show, shows[tv.current_show], start_index=0)
                    await update_panel()
 
        prev_state = state
 
 
# ─────────────────────────── MAIN CONTROL VIEW ─────────────────────────────
 
class MainControlView(View):
    """
    Row 0: ⏮ Prev | ⏸ Pause/▶ Resume | ⏭ Skip | 🔉 Vol- | 🔊 Vol+
    Row 1: 📺 Pick/Switch Show | 🔀 Shuffle ON/OFF
    """
    def __init__(self):
        super().__init__(timeout=None)
 
    @discord.ui.button(label="⏮  Prev", style=discord.ButtonStyle.secondary,
                       custom_id="tv_prev", row=0)
    async def prev_ep(self, inter: discord.Interaction, btn: Button):
        if not tv.current_show:
            return await inter.response.send_message("Nothing is playing.", ephemeral=True)
        async with player_lock:
            tv.prev_episode()
        await asyncio.sleep(PANEL_REFRESH_DELAY)
        await inter.response.edit_message(embed=build_embed(), view=build_main_view())
 
    @discord.ui.button(label="⏸  Pause", style=discord.ButtonStyle.primary,
                       custom_id="tv_pause", row=0)
    async def pause_play(self, inter: discord.Interaction, btn: Button):
        if not tv.current_show:
            return await inter.response.send_message("Nothing is playing.", ephemeral=True)
        async with player_lock:
            tv.toggle_pause()
        await inter.response.edit_message(embed=build_embed(), view=build_main_view())
 
    @discord.ui.button(label="⏭  Skip", style=discord.ButtonStyle.secondary,
                       custom_id="tv_skip", row=0)
    async def next_ep(self, inter: discord.Interaction, btn: Button):
        if not tv.current_show:
            return await inter.response.send_message("Nothing is playing.", ephemeral=True)
        if tv.shuffle_mode:
            await inter.response.defer()
            async with player_lock:
                show_name = tv.pick_shuffle_show()
                shows     = get_shows()
                episodes  = shows[show_name]
                ep_index  = random.randint(0, len(episodes) - 1)
                tv.load_show(show_name, episodes, start_index=ep_index)
            await inter.edit_original_response(embed=build_embed(), view=build_main_view())
        else:
            async with player_lock:
                tv.next_episode()
            await asyncio.sleep(PANEL_REFRESH_DELAY)
            await inter.response.edit_message(embed=build_embed(), view=build_main_view())
 
    @discord.ui.button(label="🔉  Vol -", style=discord.ButtonStyle.secondary,
                       custom_id="tv_vold", row=0)
    async def vol_down(self, inter: discord.Interaction, btn: Button):
        tv.set_volume(tv.get_volume() - 10)
        await inter.response.edit_message(embed=build_embed(), view=build_main_view())
 
    @discord.ui.button(label="🔊  Vol +", style=discord.ButtonStyle.secondary,
                       custom_id="tv_volu", row=0)
    async def vol_up(self, inter: discord.Interaction, btn: Button):
        tv.set_volume(tv.get_volume() + 10)
        await inter.response.edit_message(embed=build_embed(), view=build_main_view())
 
    @discord.ui.button(label="📺  Pick Show", style=discord.ButtonStyle.primary,
                       custom_id="tv_shows", row=1)
    async def switch_show(self, inter: discord.Interaction, btn: Button):
        shows = get_shows()
        if not shows:
            return await inter.response.send_message("No shows found!", ephemeral=True)
        await inter.response.send_message(
            embed=show_browser_embed(shows, 0),
            view=ShowBrowserView(shows, 0),
            ephemeral=True,
        )
 
    @discord.ui.button(label="🔀  Shuffle: OFF", style=discord.ButtonStyle.secondary,
                       custom_id="tv_shuffle", row=1)
    async def toggle_shuffle(self, inter: discord.Interaction, btn: Button):
        async with player_lock:
            tv.shuffle_mode = not tv.shuffle_mode
            if tv.shuffle_mode:
                show_name = tv.pick_shuffle_show()
                shows     = get_shows()
                episodes  = shows[show_name]
                ep_index  = random.randint(0, len(episodes) - 1)
                tv.load_show(show_name, episodes, start_index=ep_index)
                log.info("Shuffle ON — starting with %s ep %d", show_name, ep_index + 1)
        await inter.response.edit_message(embed=build_embed(), view=build_main_view())
 
 
def build_main_view() -> MainControlView:
    """
    Construct MainControlView and patch dynamic button labels/styles
    based on current player state.
    """
    view = MainControlView()
    for item in view.children:
        cid = getattr(item, 'custom_id', None)
 
        if cid == 'tv_pause':
            # Reflect actual paused state
            if tv.paused:
                item.label = "▶  Resume"
                item.style = discord.ButtonStyle.success
            else:
                item.label = "⏸  Pause"
                item.style = discord.ButtonStyle.primary
 
        elif cid == 'tv_shuffle':
            if tv.shuffle_mode:
                item.label = "🔀  Shuffle: ON"
                item.style = discord.ButtonStyle.success
            else:
                item.label = "🔀  Shuffle: OFF"
                item.style = discord.ButtonStyle.secondary
 
        elif cid == 'tv_shows':
            item.label = "📺  Switch Show" if tv.current_show else "📺  Pick Show"
 
    return view
 
 
# ─────────────────────────── SHOW BROWSER ──────────────────────────────────
 
def show_browser_embed(shows: dict, page: int) -> discord.Embed:
    names    = list(shows.keys())
    total_pg = max(1, (len(names) + SHOWS_PER_PAGE - 1) // SHOWS_PER_PAGE)
    return discord.Embed(
        title=f"📺  Pick a Show  ·  Page {page + 1} of {total_pg}",
        description="Click a show name to browse its episodes.",
        color=0x57f287,
    )
 
 
class ShowBrowserView(View):
    def __init__(self, shows: dict, page: int = 0):
        super().__init__(timeout=120)
        self.shows = shows
        self.page  = page
 
        names      = list(shows.keys())
        start      = page * SHOWS_PER_PAGE
        end        = min(start + SHOWS_PER_PAGE, len(names))
 
        for i, name in enumerate(names[start:end]):
            btn = Button(label=name[:40], style=discord.ButtonStyle.primary, row=i // 5)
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
        async def cb(inter: discord.Interaction):
            shows    = get_shows()
            episodes = shows[show_name]
            await inter.response.edit_message(
                embed=episode_browser_embed(show_name, episodes, 0),
                view=EpisodeBrowserView(show_name, episodes, 0),
            )
        return cb
 
    def _make_page_cb(self, new_page: int):
        async def cb(inter: discord.Interaction):
            shows = get_shows()
            await inter.response.edit_message(
                embed=show_browser_embed(shows, new_page),
                view=ShowBrowserView(shows, new_page),
            )
        return cb
 
 
# ─────────────────────────── EPISODE BROWSER ───────────────────────────────
 
def episode_browser_embed(show_name, episodes, page) -> discord.Embed:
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
        footer += f"  ·  ▶ marks current episode"
    e.set_footer(text=footer)
    return e
 
 
class EpisodeBrowserView(View):
    def __init__(self, show_name, episodes, page: int = 0):
        super().__init__(timeout=120)
        self.show_name = show_name
        self.episodes  = episodes
        self.page      = page
 
        start      = page * EPISODES_PER_PAGE
        end        = min(start + EPISODES_PER_PAGE, len(episodes))
        current_ep = tv.get_current_ep_index() if tv.current_show == show_name else -1
 
        for i, ep in enumerate(episodes[start:end]):
            abs_i     = start + i
            ep_num    = abs_i + 1
            label     = f"{ep_num}. {ep.stem[:20]}"
            is_active = abs_i == current_ep
            btn = Button(
                label=label,
                # Green for the currently playing episode, grey for everything else
                style=discord.ButtonStyle.success if is_active else discord.ButtonStyle.secondary,
                row=i // 5,
            )
            btn.callback = self._make_ep_cb(abs_i)
            self.add_item(btn)
 
        back = Button(label="🔙 Shows", style=discord.ButtonStyle.primary, row=4)
        back.callback = self._back_to_shows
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
        async def cb(inter: discord.Interaction):
            async with player_lock:
                tv.shuffle_mode = False
                tv.load_show(self.show_name, self.episodes, start_index=index)
            ep_name = self.episodes[index].stem
            await inter.response.edit_message(
                embed=discord.Embed(
                    title="▶  Now Playing",
                    description=(
                        f"**{self.show_name}**\n"
                        f"```{ep_name}```\n"
                        f"Episode {index + 1} of {len(self.episodes)}"
                    ),
                    color=0x57f287,
                ).set_footer(text="You can close this menu. The control panel has updated."),
                view=None,
            )
            await update_panel()
        return cb
 
    def _make_page_cb(self, new_page: int):
        async def cb(inter: discord.Interaction):
            await inter.response.edit_message(
                embed=episode_browser_embed(self.show_name, self.episodes, new_page),
                view=EpisodeBrowserView(self.show_name, self.episodes, new_page),
            )
        return cb
 
    async def _back_to_shows(self, inter: discord.Interaction):
        shows = get_shows()
        await inter.response.edit_message(
            embed=show_browser_embed(shows, 0),
            view=ShowBrowserView(shows, 0),
        )
 
 
# ─────────────────────────── STARTUP CLEANUP ───────────────────────────────
 
async def cleanup_old_panels(channel):
    """
    Delete only previous bot panel messages (identified by embed title prefix).
    Leaves any other bot messages (notifications, errors) untouched.
    """
    deleted = 0
    async for msg in channel.history(limit=50):
        if msg.author.id != bot.user.id:
            continue
        # Only delete if it looks like a control panel (has our embed title prefix)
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
async def on_ready():
    global _ready_called, _watchdog_task
 
    # Guard: on_ready can fire more than once on reconnects
    if _ready_called:
        log.warning("on_ready fired again (reconnect) — skipping re-init")
        return
    _ready_called = True
 
    bot.add_view(MainControlView())   # re-register persistent view for button handling
 
    # Load library into memory once
    load_shows_cache()
 
    # Start watchdog only once
    _watchdog_task = bot.loop.create_task(playback_watchdog())
 
    log.info("Logged in as %s", bot.user)
 
    try:
        channel = await get_tv_channel()
    except Exception:
        log.error("Could not find TV channel ID %d — check your config", TV_CHANNEL_ID)
        return
 
    await cleanup_old_panels(channel)
    await repost_panel(channel)
    log.info("Control panel posted in #%s", channel.name)
 
 
@bot.event
async def on_message_delete(message: discord.Message):
    """If our control panel gets deleted by anyone, repost it immediately."""
    global panel_message
    if panel_message and message.id == panel_message.id:
        panel_message = None
        log.info("Panel was deleted — reposting")
        try:
            channel = await get_tv_channel()
            await repost_panel(channel)
        except Exception as e:
            log.error("Failed to repost panel: %s", e)
 
 
# ───────────────────────────────────────────────────────────────────────────
 
if __name__ == "__main__":
    if not BOT_TOKEN:
        print("[ERROR] Missing TV_BOT_TOKEN environment variable!")
    else:
        bot.run(BOT_TOKEN)