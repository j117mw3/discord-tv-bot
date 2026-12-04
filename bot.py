from __future__ import annotations
import asyncio
from typing import Optional

import discord

import core
import ui

intents = discord.Intents.default()
intents.messages = True
bot = discord.Client(intents=intents)
panel_message: Optional[discord.Message] = None
_panel_view: Optional[ui.MainControlView] = None
_watchdog_task: Optional[asyncio.Task] = None
_ready_called = False
repost_lock: Optional[asyncio.Lock] = None


async def get_tv_channel():
    return bot.get_channel(core.TV_CHANNEL_ID) or await bot.fetch_channel(core.TV_CHANNEL_ID)


def is_current_panel_message(message_id: int) -> bool:
    return panel_message is not None and panel_message.id == message_id


def is_panel_control_message(message: discord.Message) -> bool:
    if message.author.id != bot.user.id:
        return False

    if (
        message.embeds
        and message.embeds[0].title
        and message.embeds[0].title.startswith(core.PANEL_EMBED_TITLE_PREFIX)
    ):
        return True

    for row in getattr(message, "components", []):
        for child in getattr(row, "children", []):
            custom_id = getattr(child, "custom_id", None)
            if custom_id in {"tv_prev", "tv_seekback", "tv_pause", "tv_seekfwd", "tv_skip", "shows_menu"}:
                return True

    return False


async def delete_panel_message(message: Optional[discord.Message]) -> None:
    if not message:
        return
    try:
        await message.delete()
    except (discord.NotFound, discord.Forbidden):
        pass
    except discord.HTTPException as e:
        core.log.warning("Could not delete panel message %s: %s", getattr(message, "id", "unknown"), e)


async def cleanup_old_panels(channel, keep_message_id: Optional[int] = None, limit: int = 50) -> int:
    deleted = 0

    async for msg in channel.history(limit=limit):
        if not is_panel_control_message(msg):
            continue

        if keep_message_id is not None and msg.id == keep_message_id:
            continue

        try:
            await msg.delete()
            deleted += 1
        except (discord.Forbidden, discord.NotFound):
            pass
        except discord.HTTPException as e:
            core.log.warning("Could not delete old panel %s: %s", msg.id, e)

    if deleted:
        core.log.info("Cleaned up %d old panel message(s)", deleted)

    return deleted


async def repost_panel(channel) -> None:
    global panel_message, _panel_view, repost_lock

    if repost_lock is None:
        repost_lock = asyncio.Lock()

    async with repost_lock:
        old = panel_message
        panel_message = None
        _panel_view = None

        await delete_panel_message(old)

        send_kwargs = {
            "view": ui.MainControlView().sync_state(),
            "silent": True,
        }
        if not core.PANEL_HIDDEN:
            send_kwargs["embed"] = ui.build_embed()

        panel_message = await channel.send(**send_kwargs)
        _panel_view = panel_message.view if hasattr(panel_message, "view") else None
        if _panel_view is None:
            _panel_view = ui.MainControlView()

        await cleanup_old_panels(channel, keep_message_id=panel_message.id, limit=25)


async def update_panel() -> None:
    global panel_message, _panel_view

    if not panel_message:
        try:
            channel = await get_tv_channel()
            await repost_panel(channel)
        except Exception as e:
            core.log.warning("update_panel: could not repost missing panel: %s", e)
        return

    if _panel_view is None:
        _panel_view = ui.MainControlView()

    try:
        edit_kwargs = {
            "view": _panel_view.sync_state(),
        }
        if core.PANEL_HIDDEN:
            edit_kwargs["embeds"] = []
        else:
            edit_kwargs["embed"] = ui.build_embed()

        await panel_message.edit(**edit_kwargs)
    except discord.NotFound:
        core.log.info("Panel message not found during update — reposting")
        panel_message = None
        _panel_view = None
        try:
            channel = await get_tv_channel()
            await repost_panel(channel)
        except Exception as e:
            core.log.warning("update_panel: repost after NotFound failed: %s", e)
    except discord.HTTPException as e:
        core.log.warning("update_panel HTTP error: %s", e)


def wire_modules() -> None:
    core.on_update_panel = update_panel
    core.on_repost_panel = repost_panel
    core.on_get_tv_channel = get_tv_channel

    ui.get_tv_channel = get_tv_channel
    ui.repost_panel = repost_panel
    ui.update_panel = update_panel
    ui.is_current_panel_message = is_current_panel_message


async def playback_watchdog() -> None:
    while True:
        await asyncio.sleep(core.WATCHDOG_INTERVAL)
        try:
            await update_panel()
        except Exception as e:
            core.log.error("[Watchdog] Unhandled exception: %s", e, exc_info=True)


@bot.event
async def on_ready() -> None:
    global repost_lock
    repost_lock = asyncio.Lock()
    global _ready_called, _watchdog_task

    if _ready_called:
        return
    _ready_called = True

    core.log.info("Logged in as %s (%s)", bot.user, bot.user.id)

    wire_modules()

    core.tv._loop = asyncio.get_running_loop()

    core.load_shows_cache()
    core.load_streams_cache()
    core.load_queue()

    channel = await get_tv_channel()

    await cleanup_old_panels(channel)

    state = core.load_state()
    shows = core.get_shows()

    media_kind = state.get("media_kind", core.MEDIA_KIND_SHOW)
    show_name = state.get("show")
    episode_index = state.get("episode", 0)
    position_ms = state.get("position_ms", 0)
    saved_volume = state.get("volume", 70)
    saved_shuffle_mode = state.get("shuffle_mode", core.SHUFFLE_OFF)
    core.PANEL_HIDDEN = state.get("panel_hidden", False)

    if media_kind == core.MEDIA_KIND_STREAM:
        stream_category = state.get("stream_category", "")
        stream_name = state.get("stream_name", "")
        stream_original_url = state.get("stream_original_url", "")
        stream_url = state.get("stream_url", "")
        stream_source_type = state.get("stream_source_type", "")
        stream = core.get_stream_by_name(stream_category, stream_name) if stream_category and stream_name else None

        core.tv.shuffle_mode = saved_shuffle_mode
        core.tv.set_volume(saved_volume)

        restore_category = stream_category or core.USER_STREAMS_CATEGORY
        restore_name = stream_name or (stream.get("name") if stream else "Restored Stream")
        restore_url = stream_original_url or stream_url or (stream.get("url") if stream else "")
        restore_source_type = stream_source_type or (stream.get("source_type", "") if stream else "")

        if restore_name and restore_url:
            async with core.player_lock:
                core.tv.play_stream(restore_category, restore_name, restore_url, restore_source_type)
                core.tv.set_volume(saved_volume)
            core.log_history(
                f"Stream · {restore_category}",
                restore_name,
                0,
                "restore",
                user="Auto",
                stream_url=restore_url,
                stream_original_url=restore_url,
                stream_source_type=restore_source_type,
                stream_category=restore_category,
            )
    elif show_name and show_name in shows:
        episodes = shows[show_name]
        episode_index = max(0, min(episode_index, len(episodes) - 1))

        async with core.player_lock:
            core.tv.shuffle_mode = saved_shuffle_mode
            core.tv.load_show(show_name, episodes, start_index=episode_index)
            core.tv.set_volume(saved_volume)

        if position_ms > 0:
            core.tv.restore_position(position_ms)

        ep_name = episodes[episode_index].stem
        core.log_history(
            show_name,
            ep_name,
            episode_index,
            "restore",
            user="Auto",
        )
    else:
        core.tv.shuffle_mode = saved_shuffle_mode
        core.tv.set_volume(saved_volume)

    await repost_panel(channel)

    if _watchdog_task is None or _watchdog_task.done():
        _watchdog_task = asyncio.create_task(playback_watchdog())


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.id == bot.user.id:
        return

    if message.channel.id == core.TV_CHANNEL_ID:
        core.log.info("Message in TV channel from %s, reposting panel", message.author.name)
        try:
            await repost_panel(message.channel)
            core.log.info("Panel reposted successfully")
        except Exception as e:
            core.log.error("Could not repost panel after chat message: %s", e, exc_info=True)


@bot.event
async def on_error(event: str, *args, **kwargs) -> None:
    core.log.exception("Unhandled Discord event error in %s", event)


def main() -> None:
    wire_modules()

    if not core.BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN is empty. Set TV_BOT_TOKEN in your environment "
            "or expose BOT_TOKEN from core.py."
        )

    if core.TV_CHANNEL_ID <= 0:

        raise RuntimeError("TV_CHANNEL_ID must be set in the environment")

    bot.run(core.BOT_TOKEN)


if __name__ == "__main__":
    main()
