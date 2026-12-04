# ui.py
from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import discord
from discord.ui import Button, Select, View

import core


# ─────────────────────────── CALLBACK HOOKS ────────────────────────────────
# Wired by bot.py to avoid circular imports.

get_tv_channel: Optional[Callable] = None
repost_panel: Optional[Callable] = None
update_panel: Optional[Callable] = None


# ─────────────────────────── EMBED BUILDER ─────────────────────────────────

MODE_LABELS = {
    core.SHUFFLE_OFF: "Normal",
    core.SHUFFLE_EPISODES: "Shuffle Episodes",
    core.SHUFFLE_SHOWS: "Shuffle in Show",
}


def build_embed() -> discord.Embed:
    if not core.tv.current_show:
        e = discord.Embed(
            title=f"{core.PANEL_EMBED_TITLE_PREFIX}  TV Remote",
            description="Nothing playing — use the **Shows** menu to get started.",
            color=0x2B2D31,
        )
        e.set_footer(text=core.library_stats())
        return e

    ep_idx = core.tv.get_current_ep_index()
    ep_tot = len(core.tv.episodes)
    ep_name = core.tv.get_current_ep_name() or "Unknown"
    vol = core.tv.get_volume()
    cur_ms = core.tv.get_time_ms()
    len_ms = core.tv.get_length_ms()
    paused = core.tv.is_paused()
    status = "⏸  Paused" if paused else "▶  Playing"
    mode = MODE_LABELS.get(core.tv.shuffle_mode, "Normal")

    shuffle_icon = "" if core.tv.shuffle_mode == core.SHUFFLE_OFF else (
        "  🔀" if core.tv.shuffle_mode == core.SHUFFLE_EPISODES else "  🎲"
    )

    if paused:
        color = 0xF0A500
    elif core.tv.shuffle_mode != core.SHUFFLE_OFF:
        color = 0x57F287
    else:
        color = 0x5865F2

    if len_ms > 0:
        bar = core.progress_bar(cur_ms, len_ms)
        progress = f"`{core.format_ms(cur_ms)}` {bar} `{core.format_ms(len_ms)}`"
    else:
        progress = "`--:-- " + "░" * core.PROGRESS_BAR_SIZE + " --:--`"

    e = discord.Embed(
        title=f"{core.PANEL_EMBED_TITLE_PREFIX}  {core.tv.current_show}{shuffle_icon}  •  🔊 {vol}%",
        color=color,
    )

    e.add_field(name="Status", value=status, inline=True)
    e.add_field(name="Episode", value=f"{ep_idx + 1} of {ep_tot}", inline=True)
    e.add_field(name="Mode", value=mode, inline=True)
    e.add_field(name="Now Playing", value=f"**{ep_name}**", inline=False)
    e.add_field(name="Progress", value=progress, inline=False)

    if core.play_queue:
        q = core.play_queue[0]
        qty = f"+{len(core.play_queue) - 1} more" if len(core.play_queue) > 1 else "only item"
        e.add_field(
            name="⏭  Up Next (Queue)",
            value=(
                f"**{q['show_name']}** — Ep {q['episode_index'] + 1}: "
                f"{q['episode_name'][:40]}\n({qty} in queue)"
            ),
            inline=False,
        )


    if core.tv.last_error:
        e.add_field(name="⚠️ Error", value=core.tv.last_error[:200], inline=False)

    footer = core.library_stats()
    if core.tv.shuffle_mode == core.SHUFFLE_SHOWS:
        footer += "  ·  Random episode in show, then new show on end"
    e.set_footer(text=footer)
    return e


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

        suggestions = core.load_suggestions()
        entry = {
            "show_name": name,
            "suggested_by": inter.user.display_name,
            "timestamp": time.time(),
            "message_id": None,
        }
        suggestions.append(entry)
        core.save_suggestions(suggestions)

        try:
            if get_tv_channel is None:
                raise RuntimeError("get_tv_channel callback is not wired")
            channel = await get_tv_channel()
            msg = await channel.send(
                embed=discord.Embed(
                    title="💡  New Show Suggestion",
                    description=f"**{name}**\nSuggested by {inter.user.display_name}",
                    color=0xF0A500,
                ).set_footer(text="React ✅ to upvote  ·  React ❌ to downvote"),
                silent=True,
            )
            await msg.add_reaction("✅")
            await msg.add_reaction("❌")
            suggestions[-1]["message_id"] = msg.id
            core.save_suggestions(suggestions)
        except Exception as e:
            core.log.warning("Could not post suggestion: %s", e)

        await inter.response.send_message(
            f"✅ **{name}** has been posted to chat for everyone to vote on!",
            ephemeral=True,
        )


# ─────────────────────────── SIMPLE VIEWS ──────────────────────────────────

class SuggestionsView(View):
    def __init__(self) -> None:
        super().__init__(timeout=120)

    @discord.ui.button(label="➕  Suggest a Show", style=discord.ButtonStyle.primary, row=0)
    async def add_suggestion(self, inter: discord.Interaction, btn: Button) -> None:
        await inter.response.send_modal(SuggestionModal())


class HistoryView(View):
    def __init__(self) -> None:
        super().__init__(timeout=120)


class QueueView(View):
    def __init__(self) -> None:
        super().__init__(timeout=120)
        self._sync_buttons()

    def _sync_buttons(self) -> "QueueView":
        for item in self.children:
            cid = getattr(item, "custom_id", None)
            if cid in ("qv_playnext", "qv_clear"):
                item.disabled = len(core.play_queue) == 0
        return self

    @discord.ui.button(
        label="➕  Browse to Add",
        style=discord.ButtonStyle.primary,
        custom_id="qv_browse",
        row=0,
    )
    async def browse_to_add(self, inter: discord.Interaction, btn: Button) -> None:
        shows = core.get_shows()
        if not shows:
            await inter.response.send_message("No shows found!", ephemeral=True)
            return

        await inter.response.edit_message(
            embed=show_browser_embed(shows, 0, queue_mode=True),
            view=ShowBrowserView(shows, 0, queue_mode=True),
            attachments=[],
        )

    @discord.ui.button(
        label="▶  Play Next Now",
        style=discord.ButtonStyle.success,
        custom_id="qv_playnext",
        row=0,
    )
    async def play_next(self, inter: discord.Interaction, btn: Button) -> None:
        if not core.play_queue:
            await inter.response.edit_message(
                embed=core.build_queue_embed(),
                view=self._sync_buttons(),
            )
            return

        shows = core.get_shows()
        item = core.play_queue.pop(0)
        core.save_queue()

        q_show = item["show_name"]
        q_ep = item["episode_index"]

        if q_show not in shows:
            await inter.response.edit_message(
                embed=discord.Embed(
                    title="⚠️  Show Not Found",
                    description=f"**{q_show}** is no longer in the library.",
                    color=0xE74C3C,
                ),
                view=self._sync_buttons(),
            )
            return

        async with core.player_lock:
            core.tv.load_show(q_show, shows[q_show], start_index=q_ep)

        core.log_history(
            q_show,
            shows[q_show][q_ep].stem,
            q_ep,
            "auto:queue",
            user=inter.user.display_name,
        )

        await inter.response.edit_message(
            embed=discord.Embed(
                title="▶  Loading from Queue",
                description=(
                    f"**{q_show}**\nEp {q_ep + 1}: {item['episode_name']}\n\n"
                    f"{len(core.play_queue)} item(s) remaining."
                ),
                color=0x57F287,
            ),
            view=None,
            attachments=[],
        )

        if get_tv_channel is not None and repost_panel is not None:
            channel = await get_tv_channel()
            await repost_panel(channel)

    @discord.ui.button(
        label="🗑  Clear Queue",
        style=discord.ButtonStyle.danger,
        custom_id="qv_clear",
        row=0,
    )
    async def clear_queue(self, inter: discord.Interaction, btn: Button) -> None:
        core.play_queue.clear()
        core.save_queue()
        await inter.response.edit_message(
            embed=core.build_queue_embed(),
            view=self._sync_buttons(),
        )


# ─────────────────────────── SHOWS MENU ────────────────────────────────────

class ShowsMenu(Select):
    def __init__(self) -> None:
        mode_label = MODE_LABELS.get(core.tv.shuffle_mode, "Normal")
        vol = core.tv.get_volume()

        options = [
            discord.SelectOption(
                label="Browse Shows",
                value="browse",
                description="Open the show browser",
                emoji="📺",
            ),
            discord.SelectOption(
                label="Suggestions",
                value="suggestions",
                description="Open show suggestions",
                emoji="💡",
            ),
            discord.SelectOption(
                label=f"Shuffle Mode ({mode_label})",
                value="shuffle",
                description="Cycle shuffle mode",
                emoji="🔀",
            ),
            discord.SelectOption(
                label="Refresh Library",
                value="refresh",
                description="Rescan C:\\Shows",
                emoji="🔄",
            ),
            discord.SelectOption(
                label="Watch History",
                value="history",
                description="Show recent history",
                emoji="📜",
            ),
            discord.SelectOption(
                label="TV Queue",
                value="queue",
                description="Show queued episodes",
                emoji="📑",
            ),
            discord.SelectOption(
                label=f"Volume Down ({vol}%)",
                value="voldown",
                description="Lower VLC volume by 10%",
                emoji="🔉",
            ),
            discord.SelectOption(
                label=f"Volume Up ({vol}%)",
                value="volup",
                description="Raise VLC volume by 10%",
                emoji="🔊",
            ),
        ]

        super().__init__(
            placeholder="Shows",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="shows_menu",
            row=1,
        )

    async def callback(self, inter: discord.Interaction) -> None:
        choice = self.values[0]

        if choice == "browse":
            shows = core.get_shows()
            if not shows:
                await inter.response.send_message("No shows found!", ephemeral=True)
                return
            await inter.response.send_message(
                embed=show_browser_embed(shows, 0),
                view=ShowBrowserView(shows, 0),
                ephemeral=True,
            )
            return

        if choice == "suggestions":
            await inter.response.send_message(
                embed=core.build_suggestions_embed(),
                view=SuggestionsView(),
                ephemeral=True,
            )
            return

        if choice == "shuffle":
            if core.tv.shuffle_mode == core.SHUFFLE_OFF:
                core.tv.shuffle_mode = core.SHUFFLE_EPISODES
            elif core.tv.shuffle_mode == core.SHUFFLE_EPISODES:
                core.tv.shuffle_mode = core.SHUFFLE_SHOWS
            else:
                core.tv.shuffle_mode = core.SHUFFLE_OFF

            core.log.info("Shuffle → %s", core.tv.shuffle_mode)
            core.save_state(core.tv)

            if update_panel is not None:
                await update_panel()

            await inter.response.send_message(
                embed=discord.Embed(
                    title="🔀  Shuffle Mode Updated",
                    description=f"Now set to **{MODE_LABELS.get(core.tv.shuffle_mode, 'Normal')}****.**".replace("****", "**"),
                    color=0x57F287,
                ),
                ephemeral=True,
            )
            return

        if choice == "refresh":
            await inter.response.defer(ephemeral=True)

            core.load_shows_cache()

            if update_panel is not None:
                await update_panel()

            await inter.followup.send(
                embed=discord.Embed(
                    title="🔄  Library Refreshed",
                    description=core.library_stats(),
                    color=0x57F287,
                ),
                ephemeral=True,
            )
            return

        if choice == "history":
            await inter.response.send_message(
                embed=core.build_history_embed(),
                view=HistoryView(),
                ephemeral=True,
            )
            return

        if choice == "queue":
            await inter.response.send_message(
                embed=core.build_queue_embed(),
                view=QueueView(),
                ephemeral=True,
            )
            return

        if choice == "voldown":
            async with core.player_lock:
                core.tv.set_volume(core.tv.get_volume() - 10)

            if update_panel is not None:
                await update_panel()

            await inter.response.send_message(
                embed=discord.Embed(
                    title="🔉  Volume Updated",
                    description=f"Volume is now **{core.tv.get_volume()}%**.",
                    color=0x57F287,
                ),
                ephemeral=True,
            )
            return

        if choice == "volup":
            async with core.player_lock:
                core.tv.set_volume(core.tv.get_volume() + 10)

            if update_panel is not None:
                await update_panel()

            await inter.response.send_message(
                embed=discord.Embed(
                    title="🔊  Volume Updated",
                    description=f"Volume is now **{core.tv.get_volume()}%**.",
                    color=0x57F287,
                ),
                ephemeral=True,
            )
            return


# ─────────────────────────── MAIN CONTROL VIEW ─────────────────────────────

class MainControlView(View):
    """
    Row 0: ⏮ Prev Ep | ◀10s | ⏸/▶ Pause | 10s▶ | ⏭ Skip Ep
    Row 1: Shows dropdown
    """
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(ShowsMenu())

    def sync_state(self) -> "MainControlView":
        for item in self.children:
            cid = getattr(item, "custom_id", None)

            if cid == "tv_pause":
                if core.tv.is_paused():
                    item.label = "▶  Resume"
                    item.style = discord.ButtonStyle.success
                else:
                    item.label = "⏸  Pause"
                    item.style = discord.ButtonStyle.primary

            elif cid == "shows_menu":
                mode_label = MODE_LABELS.get(core.tv.shuffle_mode, "Normal")
                vol = core.tv.get_volume()
                item.options = [
                    discord.SelectOption(
                        label="Browse Shows",
                        value="browse",
                        description="Open the show browser",
                        emoji="📺",
                    ),
                    discord.SelectOption(
                        label="Suggestions",
                        value="suggestions",
                        description="Open show suggestions",
                        emoji="💡",
                    ),
                    discord.SelectOption(
                        label=f"Shuffle Mode ({mode_label})",
                        value="shuffle",
                        description="Cycle shuffle mode",
                        emoji="🔀",
                    ),
                    discord.SelectOption(
                        label="Refresh Library",
                        value="refresh",
                        description="Rescan C:\\Shows",
                        emoji="🔄",
                    ),
                    discord.SelectOption(
                        label="Watch History",
                        value="history",
                        description="Show recent history",
                        emoji="📜",
                    ),
                    discord.SelectOption(
                        label="TV Queue",
                        value="queue",
                        description="Show queued episodes",
                        emoji="📑",
                    ),
                    discord.SelectOption(
                        label=f"Volume Down ({vol}%)",
                        value="voldown",
                        description="Lower VLC volume by 10%",
                        emoji="🔉",
                    ),
                    discord.SelectOption(
                        label=f"Volume Up ({vol}%)",
                        value="volup",
                        description="Raise VLC volume by 10%",
                        emoji="🔊",
                    ),
                ]

        return self

    @discord.ui.button(
        label="⏮  Prev Ep",
        style=discord.ButtonStyle.secondary,
        custom_id="tv_prev",
        row=0,
    )
    async def prev_ep(self, inter: discord.Interaction, btn: Button) -> None:
        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return
        if core.tv.current_index == 0:
            await inter.response.send_message("Already on episode 1.", ephemeral=True)
            return

        async with core.player_lock:
            core.tv.prev_episode()

        await asyncio.sleep(core.PANEL_REFRESH_DELAY)
        core.log_history(
            core.tv.current_show,
            core.tv.get_current_ep_name() or "",
            core.tv.current_index,
            "prev",
            user=inter.user.display_name,
        )
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(
        label="◀ 10s",
        style=discord.ButtonStyle.secondary,
        custom_id="tv_seekback",
        row=0,
    )
    async def seek_back(self, inter: discord.Interaction, btn: Button) -> None:
        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return
        core.tv.seek_relative(-core.SEEK_SECONDS)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(
        label="⏸  Pause",
        style=discord.ButtonStyle.primary,
        custom_id="tv_pause",
        row=0,
    )
    async def pause_play(self, inter: discord.Interaction, btn: Button) -> None:
        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return

        async with core.player_lock:
            core.tv.toggle_pause()

        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(
        label="10s ▶",
        style=discord.ButtonStyle.secondary,
        custom_id="tv_seekfwd",
        row=0,
    )
    async def seek_fwd(self, inter: discord.Interaction, btn: Button) -> None:
        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return
        core.tv.seek_relative(core.SEEK_SECONDS)
        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())

    @discord.ui.button(
        label="Skip Ep ⏭",
        style=discord.ButtonStyle.secondary,
        custom_id="tv_skip",
        row=0,
    )
    async def next_ep(self, inter: discord.Interaction, btn: Button) -> None:
        if not core.tv.current_show:
            await inter.response.send_message("Nothing is playing.", ephemeral=True)
            return

        if core.tv.shuffle_mode == core.SHUFFLE_EPISODES:
            async with core.player_lock:
                show_name = core.tv.pick_shuffle_show()
                if show_name:
                    episodes = core.get_shows()[show_name]
                    ep_index = random.randint(0, len(episodes) - 1)
                    core.tv.load_show(show_name, episodes, start_index=ep_index)
                    core.log_history(
                        show_name,
                        episodes[ep_index].stem,
                        ep_index,
                        "auto:shuffle",
                        user=inter.user.display_name,
                    )
        elif core.tv.shuffle_mode == core.SHUFFLE_SHOWS:
            async with core.player_lock:
                ep_index = core.tv.pick_random_episode_in_current_show()
                core.tv.play_index(ep_index)
                core.log_history(
                    core.tv.current_show,
                    core.tv.get_current_ep_name() or "",
                    ep_index,
                    "auto:shuffle",
                    user=inter.user.display_name,
                )
        else:
            async with core.player_lock:
                core.tv.next_episode()
            await asyncio.sleep(core.PANEL_REFRESH_DELAY)
            core.log_history(
                core.tv.current_show,
                core.tv.get_current_ep_name() or "",
                core.tv.current_index,
                "skipped",
                user=inter.user.display_name,
            )

        await inter.response.edit_message(embed=build_embed(), view=self.sync_state())



# ─────────────────────────── SHOW BROWSER ──────────────────────────────────

def show_browser_embed(
    shows: dict[str, List[Path]],
    page: int,
    queue_mode: bool = False,
) -> discord.Embed:
    names = list(shows.keys())
    total_pg = max(1, (len(names) + core.SHOWS_PER_PAGE - 1) // core.SHOWS_PER_PAGE)
    start = page * core.SHOWS_PER_PAGE
    end = min(start + core.SHOWS_PER_PAGE, len(names))

    lines = []
    for i, show_name in enumerate(names[start:end], start=1):
        ep_count = len(shows[show_name])
        marker = "▶ " if core.tv.current_show == show_name and not queue_mode else ""
        lines.append(f"`{i:>2}.` {marker}**{show_name}**  ·  {ep_count} ep")

    prefix = "📑" if queue_mode else "📺"
    title = f"{prefix}  Show Browser  ·  Page {page + 1} of {total_pg}"
    footer = (
        f"{len(names)} shows in library — click a show to add to queue"
        if queue_mode else
        f"{len(names)} shows in library — click a show to browse episodes"
    )

    e = discord.Embed(
        title=title,
        description="\n".join(lines) if lines else "No shows found.",
        color=0x5865F2,
    )
    if core.tv.current_show and not queue_mode:
        footer += "  ·  ▶ = current show"
    e.set_footer(text=footer)
    return e


class ShowBrowserView(View):
    def __init__(self, shows: dict[str, List[Path]], page: int = 0, queue_mode: bool = False) -> None:
        super().__init__(timeout=120)
        self.shows = shows
        self.page = page
        self.queue_mode = queue_mode

        names = list(shows.keys())
        total_pg = max(1, (len(names) + core.SHOWS_PER_PAGE - 1) // core.SHOWS_PER_PAGE)
        start = page * core.SHOWS_PER_PAGE
        end = min(start + core.SHOWS_PER_PAGE, len(names))

        for i, show_name in enumerate(names[start:end]):
            row = i // 5
            btn = Button(
                label=show_name[:40],
                style=discord.ButtonStyle.primary,
                row=row,
            )
            btn.callback = self._make_show_cb(show_name)
            self.add_item(btn)

        nav_row = 4
        if page > 0:
            prev_btn = Button(label="⬅ Prev", style=discord.ButtonStyle.secondary, row=nav_row)
            prev_btn.callback = self._make_page_cb(page - 1)
            self.add_item(prev_btn)

        if page < total_pg - 1:
            next_btn = Button(label="Next ➡", style=discord.ButtonStyle.secondary, row=nav_row)
            next_btn.callback = self._make_page_cb(page + 1)
            self.add_item(next_btn)

    def _make_show_cb(self, show_name: str):
        async def cb(inter: discord.Interaction) -> None:
            shows = core.get_shows()
            seasons, root_episodes = core.get_show_seasons(show_name)
            art = core.find_show_art(show_name)

            if seasons:
                embed = season_browser_embed(
                    show_name,
                    seasons,
                    root_episodes,
                    queue_mode=self.queue_mode,
                )
                view = SeasonBrowserView(
                    show_name,
                    seasons,
                    root_episodes,
                    queue_mode=self.queue_mode,
                )
            else:
                episodes = shows[show_name]
                embed = episode_browser_embed(
                    show_name,
                    episodes,
                    0,
                    queue_mode=self.queue_mode,
                )
                view = EpisodeBrowserView(
                    show_name,
                    episodes,
                    0,
                    queue_mode=self.queue_mode,
                )

            if art:
                f = discord.File(str(art), filename="poster.jpg")
                embed.set_thumbnail(url="attachment://poster.jpg")
                await inter.response.edit_message(embed=embed, view=view, attachments=[f])
            else:
                await inter.response.edit_message(embed=embed, view=view, attachments=[])

        return cb

    def _make_page_cb(self, new_page: int):
        async def cb(inter: discord.Interaction) -> None:
            shows = core.get_shows()
            await inter.response.edit_message(
                embed=show_browser_embed(shows, new_page, queue_mode=self.queue_mode),
                view=ShowBrowserView(shows, new_page, queue_mode=self.queue_mode),
                attachments=[],
            )
        return cb


# ─────────────────────────── SEASON BROWSER ────────────────────────────────

def season_browser_embed(
    show_name: str,
    seasons: List[core.SeasonEntry],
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
        color=0x5865F2,
    ).set_footer(text="Click a season to see its episodes")


class SeasonBrowserView(View):
    def __init__(
        self,
        show_name: str,
        seasons: List[core.SeasonEntry],
        root_episodes: List[Path],
        queue_mode: bool = False,
    ) -> None:
        super().__init__(timeout=120)
        self.show_name = show_name
        self.seasons = seasons
        self.root_episodes = root_episodes
        self.queue_mode = queue_mode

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
        seasons = self.seasons
        root_episodes = self.root_episodes
        show_name = self.show_name
        queue_mode = self.queue_mode

        async def cb(inter: discord.Interaction) -> None:
            art = core.find_show_art(show_name)
            embed = episode_browser_embed(show_name, episodes, 0, queue_mode=queue_mode)
            view = EpisodeBrowserView(
                show_name,
                episodes,
                0,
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
        shows = core.get_shows()
        await inter.response.edit_message(
            embed=show_browser_embed(shows, 0, queue_mode=self.queue_mode),
            view=ShowBrowserView(shows, 0, queue_mode=self.queue_mode),
            attachments=[],
        )


# ─────────────────────────── EPISODE BROWSER ───────────────────────────────

_SeasonContext = Optional[Tuple[List[core.SeasonEntry], List[Path]]]


def episode_browser_embed(
    show_name: str,
    episodes: List[Path],
    page: int,
    queue_mode: bool = False,
) -> discord.Embed:
    total_pg = max(1, (len(episodes) + core.EPISODES_PER_PAGE - 1) // core.EPISODES_PER_PAGE)
    start = page * core.EPISODES_PER_PAGE
    end = min(start + core.EPISODES_PER_PAGE, len(episodes))
    current_ep = core.tv.get_current_ep_index() if core.tv.current_show == show_name else -1

    lines = []
    for i, ep in enumerate(episodes[start:end]):
        abs_i = start + i
        marker = "▶ " if abs_i == current_ep else "   "
        lines.append(f"`{abs_i + 1:>3}.`{marker}{ep.stem[:63]}")

    prefix = "📑" if queue_mode else "📺"
    e = discord.Embed(
        title=f"{prefix}  {show_name}  ·  Page {page + 1} of {total_pg}",
        description="\n".join(lines),
        color=0x5865F2,
    )

    footer = (
        f"{len(episodes)} episodes — click to add to queue"
        if queue_mode else
        f"{len(episodes)} episodes total — click to play"
    )
    if current_ep >= 0 and not queue_mode:
        footer += "  ·  ▶ = now playing"
    e.set_footer(text=footer)
    return e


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
        self.show_name = show_name
        self.episodes = episodes
        self.page = page
        self.season_context = season_context
        self.queue_mode = queue_mode

        start = page * core.EPISODES_PER_PAGE
        end = min(start + core.EPISODES_PER_PAGE, len(episodes))
        current_ep = core.tv.get_current_ep_index() if core.tv.current_show == show_name else -1

        for i, ep in enumerate(episodes[start:end]):
            abs_i = start + i
            label = ep.stem[:40] or f"Episode {abs_i + 1}"
            style = (
                discord.ButtonStyle.success
                if abs_i == current_ep and not queue_mode
                else discord.ButtonStyle.primary
            )
            row = i // 5
            if row > 3:
                break

            btn = Button(label=label, style=style, row=row)
            btn.callback = self._make_episode_cb(abs_i)
            self.add_item(btn)

        nav_row = 4

        if page > 0:
            prev_btn = Button(label="⬅ Prev", style=discord.ButtonStyle.secondary, row=nav_row)
            prev_btn.callback = self._make_page_cb(page - 1)
            self.add_item(prev_btn)

        if end < len(episodes):
            next_btn = Button(label="Next ➡", style=discord.ButtonStyle.secondary, row=nav_row)
            next_btn.callback = self._make_page_cb(page + 1)
            self.add_item(next_btn)

        if season_context is not None:
            back_btn = Button(label="🔙 Seasons", style=discord.ButtonStyle.secondary, row=nav_row)
            back_btn.callback = self._back_to_seasons
            self.add_item(back_btn)
        else:
            back_btn = Button(label="🔙 Shows", style=discord.ButtonStyle.secondary, row=nav_row)
            back_btn.callback = self._back_to_shows
            self.add_item(back_btn)

    def _make_episode_cb(self, ep_index: int):
        async def cb(inter: discord.Interaction) -> None:
            ep_name = self.episodes[ep_index].stem

            if self.queue_mode:
                core.add_to_queue(
                    self.show_name,
                    ep_index,
                    ep_name,
                    inter.user.display_name,
                )
                await inter.response.edit_message(
                    embed=discord.Embed(
                        title="📑  Added to Queue",
                        description=(
                            f"**{self.show_name}**\n"
                            f"Ep {ep_index + 1}: {ep_name}\n\n"
                            f"Queue size: **{len(core.play_queue)}**"
                        ),
                        color=0x57F287,
                    ),
                    view=None,
                    attachments=[],
                )
                return

            async with core.player_lock:
                core.tv.load_show(self.show_name, self.episodes, start_index=ep_index)

            core.log_history(
                self.show_name,
                ep_name,
                ep_index,
                "selected",
                user=inter.user.display_name,
            )

            if get_tv_channel is not None and repost_panel is not None:
                channel = await get_tv_channel()
                await repost_panel(channel)

            await inter.response.edit_message(
                embed=discord.Embed(
                    title="▶  Now Playing",
                    description=(
                        f"**{self.show_name}**\n"
                        f"Ep {ep_index + 1}: {ep_name}"
                    ),
                    color=0x57F287,
                ),
                view=None,
                attachments=[],
            )

        return cb

    def _make_page_cb(self, new_page: int):
        show_name = self.show_name
        episodes = self.episodes
        season_context = self.season_context
        queue_mode = self.queue_mode

        async def cb(inter: discord.Interaction) -> None:
            art = core.find_show_art(show_name)
            embed = episode_browser_embed(show_name, episodes, new_page, queue_mode=queue_mode)
            view = EpisodeBrowserView(
                show_name,
                episodes,
                new_page,
                season_context=season_context,
                queue_mode=queue_mode,
            )
            if art:
                f = discord.File(str(art), filename="poster.jpg")
                embed.set_thumbnail(url="attachment://poster.jpg")
                await inter.response.edit_message(embed=embed, view=view, attachments=[f])
            else:
                await inter.response.edit_message(embed=embed, view=view, attachments=[])

        return cb

    async def _back_to_seasons(self, inter: discord.Interaction) -> None:
        if self.season_context is None:
            await self._back_to_shows(inter)
            return

        seasons, root_episodes = self.season_context
        art = core.find_show_art(self.show_name)
        embed = season_browser_embed(
            self.show_name,
            seasons,
            root_episodes,
            queue_mode=self.queue_mode,
        )
        view = SeasonBrowserView(
            self.show_name,
            seasons,
            root_episodes,
            queue_mode=self.queue_mode,
        )

        if art:
            f = discord.File(str(art), filename="poster.jpg")
            embed.set_thumbnail(url="attachment://poster.jpg")
            await inter.response.edit_message(embed=embed, view=view, attachments=[f])
        else:
            await inter.response.edit_message(embed=embed, view=view, attachments=[])

    async def _back_to_shows(self, inter: discord.Interaction) -> None:
        shows = core.get_shows()
        await inter.response.edit_message(
            embed=show_browser_embed(shows, 0, queue_mode=self.queue_mode),
            view=ShowBrowserView(shows, 0, queue_mode=self.queue_mode),
            attachments=[],
        )