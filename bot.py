from __future__ import annotations
import bot_env  # Load private settings before importing the bot modules.
import asyncio
import time
from typing import Any, Coroutine, Optional

import discord

import core
import ui
from tv_overlays import Overlays
from browser_requests import BrowserRequests, canonical_youtube_share, gf2_http_url

intents = discord.Intents.default()
intents.messages = True
intents.message_content = True
browser_requests = BrowserRequests.from_environment()


class TVBotClient(discord.Client):
    async def close(self) -> None:
        await _shutdown_runtime()
        await super().close()


bot = TVBotClient(intents=intents)

panel_message: Optional[discord.Message] = None
_panel_view: Optional[ui.MainControlView] = None
_watchdog_task: Optional[asyncio.Task] = None
_library_watchdog_task: Optional[asyncio.Task] = None
_panel_repost_debounce_task: Optional[asyncio.Task] = None
_background_tasks: set[asyncio.Task] = set()
_ready_called = False
_ready_initializing = False
_shutdown_started = False
repost_lock: Optional[asyncio.Lock] = None
_tv_channel_cache: Optional[discord.abc.GuildChannel] = None
_last_panel_state_signature: Optional[tuple] = None
_last_panel_edit_at: float = 0.0

PANEL_EDIT_MIN_INTERVAL_SECONDS = 1.5
PANEL_PROGRESS_BUCKET_MS = 18_000
DISCORD_RETRY_ATTEMPTS = 10
DISCORD_RETRY_DELAYS = (2.0, 5.0, 10.0, 20.0)

_PANEL_CONTROL_IDS = {
    "tv_prev",
    "tv_pause",
    "tv_seek",
    "tv_skip",
    "shows_menu",
}


def _background_task_done(task: asyncio.Task, label: str) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return
    if error is not None:
        core.log.error("Background task '%s' failed: %s", label, error, exc_info=(type(error), error, error.__traceback__))


def _create_background_task(coro: Coroutine[Any, Any, Any], label: str) -> asyncio.Task:
    task = asyncio.create_task(coro, name=label)
    _background_tasks.add(task)
    task.add_done_callback(lambda done: _background_task_done(done, label))
    return task


async def _shutdown_runtime() -> None:
    global _shutdown_started, _watchdog_task, _library_watchdog_task, _panel_repost_debounce_task

    if _shutdown_started:
        return
    _shutdown_started = True
    core.log.info("Shutting down TV bot cleanly")

    current = asyncio.current_task()
    tasks = [
        task
        for task in list(_background_tasks)
        if task is not current and not task.done()
    ]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

    _watchdog_task = None
    _library_watchdog_task = None
    _panel_repost_debounce_task = None

    try:
        await core.tv.shutdown()
    except Exception as e:
        core.log.warning("TV player shutdown failed: %s", e, exc_info=True)


def _is_retryable_discord_http(error: discord.HTTPException) -> bool:
    status = getattr(error, "status", None)
    if status is None:
        return True
    return int(status) in {500, 502, 503, 504}


async def _with_discord_retries(label: str, operation):
    last_error: Optional[Exception] = None

    for attempt in range(1, DISCORD_RETRY_ATTEMPTS + 1):
        try:
            return await operation()
        except (discord.NotFound, discord.Forbidden):
            raise
        except discord.HTTPException as e:
            last_error = e
            if not _is_retryable_discord_http(e) or attempt >= DISCORD_RETRY_ATTEMPTS:
                raise

            delay = DISCORD_RETRY_DELAYS[min(attempt - 1, len(DISCORD_RETRY_DELAYS) - 1)]
            core.log.warning(
                "%s failed because Discord returned HTTP %s. Retrying in %.1fs (%d/%d): %s",
                label,
                getattr(e, "status", "unknown"),
                delay,
                attempt,
                DISCORD_RETRY_ATTEMPTS,
                e,
            )
            await asyncio.sleep(delay)

    if last_error is not None:
        raise last_error

    raise RuntimeError(f"{label} failed before it could run")


async def get_tv_channel():
    global _tv_channel_cache

    if _tv_channel_cache is None:
        _tv_channel_cache = bot.get_channel(core.TV_CHANNEL_ID)
        if _tv_channel_cache is None:
            async def fetch_channel():
                return await bot.fetch_channel(core.TV_CHANNEL_ID)

            _tv_channel_cache = await _with_discord_retries("fetch TV channel", fetch_channel)

    return _tv_channel_cache


def is_current_panel_message(message_id: int) -> bool:
    return panel_message is not None and panel_message.id == message_id


def is_panel_control_message(message: discord.Message) -> bool:
    if bot.user is None or message.author.id != bot.user.id:
        return False

    if message.embeds and message.embeds[0].title:
        if message.embeds[0].title.startswith(core.PANEL_EMBED_TITLE_PREFIX):
            return True

    return any(
        getattr(child, "custom_id", None) in _PANEL_CONTROL_IDS
        for row in getattr(message, "components", [])
        for child in getattr(row, "children", [])
    )


async def _safe_delete_message(message: discord.Message) -> bool:
    try:
        async def delete_message():
            await message.delete()
            return True

        return await _with_discord_retries("delete old panel message", delete_message)
    except (discord.NotFound, discord.Forbidden):
        return False
    except discord.HTTPException as e:
        core.log.warning("Could not delete message %s: %s", getattr(message, "id", "unknown"), e)
        return False


async def delete_panel_message(message: Optional[discord.Message]) -> None:
    if message is not None:
        await _safe_delete_message(message)


async def cleanup_old_panels(channel, keep_message_id: Optional[int] = None, limit: int = 50) -> int:
    deleted = 0

    async for msg in channel.history(limit=limit):
        if not is_panel_control_message(msg):
            continue
        if keep_message_id is not None and msg.id == keep_message_id:
            continue
        if await _safe_delete_message(msg):
            deleted += 1

    if deleted:
        core.log.info("Cleaned up %d old panel message(s)", deleted)

    return deleted


def _panel_progress_bucket() -> Optional[int]:
    """Return a small progress bucket so update_panel() edits the panel while media plays.

    This must include streams too. The progress embed is rebuilt only when the panel
    state signature changes; leaving streams out made YouTube/Spotify/direct-stream
    timestamps stay frozen until another state change, like Pause, forced an edit.
    """
    if not core.tv.current_show:
        return None

    try:
        current_ms = core.tv.get_time_ms()
        length_ms = core.tv.get_length_ms()
    except Exception:
        return None

    if current_ms < 0:
        return None

    # For normal videos/songs, this changes every 15 seconds. If a live stream has
    # no known length, still use elapsed time so the panel can refresh if needed.
    if length_ms <= 0 and core.tv.current_media_kind != core.MEDIA_KIND_STREAM:
        return None

    return current_ms // PANEL_PROGRESS_BUCKET_MS


def _queue_item_signature(item: dict) -> tuple:
    if not isinstance(item, dict):
        return ("unknown",)

    kind = str(item.get("media_kind") or "show").strip().lower()
    if kind == getattr(core, "MEDIA_KIND_STREAM", "stream"):
        return (
            "stream",
            item.get("queue_id"),
            item.get("stream_name"),
            item.get("stream_category"),
            item.get("stream_source_type"),
            item.get("prefetch_status"),
            item.get("spotify_prefetch_status"),
            item.get("prefetch_error"),
            item.get("spotify_prefetch_error"),
            item.get("resolved_audio_url"),
            item.get("youtube_playlist_index"),
            item.get("youtube_playlist_total"),
            item.get("spotify_collection_index"),
            item.get("spotify_collection_total"),
        )

    return (
        "show",
        item.get("show_name"),
        item.get("episode_index"),
        item.get("episode_name"),
    )


def _queue_state_signature() -> tuple:
    if not core.play_queue:
        return (0, ())

    # Include the first few visible queue items and their resolving/prefetch fields.
    # This lets the panel refresh when queued YouTube/Spotify metadata changes,
    # instead of waiting for an unrelated panel state change.
    return (
        len(core.play_queue),
        tuple(_queue_item_signature(item) for item in core.play_queue[:3]),
    )


def _build_panel_state_signature() -> tuple:
    playlist = core.tv.gf3_session
    episode = playlist.episode if playlist is not None else None
    replay = core.tv.gf2_replay
    return (
        bool(core.PANEL_HIDDEN),
        bool(getattr(core, "INTRODB_SKIP_ENABLED", False)),
        bool(getattr(core, "INTRODB_SKIP_INTROS", False)),
        bool(getattr(core, "INTRODB_SKIP_OUTROS", False)),
        core.tv.current_media_kind,
        core.tv.current_show,
        core.tv.get_current_ep_index(),
        core.tv.get_current_ep_name(),
        core.tv.current_stream_category,
        core.tv.current_stream_name,
        core.tv.current_stream_title,
        core.tv.current_stream_uploader,
        core.tv.current_stream_source_type,
        core.tv.shuffle_mode,
        core.tv.is_paused(),
        core.tv.get_effective_volume(),
        tuple(core.tv.youtube_feature_status()),
        _panel_progress_bucket(),
        core.tv.last_error,
        core.tv.gf3_notice,
        bool(playlist),
        (episode["season"], episode["episode"]) if episode else None,
        replay.mode if replay and core.tv.can_replay_gf2() else None,
        core.tv.rumble_loading,
        _queue_state_signature(),
    )


async def repost_panel(channel) -> None:
    global panel_message, _panel_view, _last_panel_state_signature, _last_panel_edit_at

    if repost_lock is None:
        return

    old: Optional[discord.Message] = None
    new_message: Optional[discord.Message] = None

    async with repost_lock:
        old = panel_message
        view = ui.MainControlView().sync_state()

        try:
            async def send_panel():
                return await channel.send(
                    view=view,
                    embed=None if core.PANEL_HIDDEN else ui.build_embed(),
                    silent=True,
                )

            new_message = await _with_discord_retries("send TV panel", send_panel)
        except discord.HTTPException as e:
            # Keep the existing panel alive if Discord refuses the replacement.
            core.log.warning(
                "Could not send replacement TV panel after retries; keeping the current panel: %s",
                e,
            )
            return

        panel_message = new_message
        _panel_view = view
        _last_panel_state_signature = _build_panel_state_signature()
        _last_panel_edit_at = time.monotonic()

    if old is not None and new_message is not None and old.id != new_message.id:
        await delete_panel_message(old)

    if new_message is not None:
        try:
            await cleanup_old_panels(channel, keep_message_id=new_message.id, limit=25)
        except discord.HTTPException as e:
            core.log.warning("Could not clean up old panels after repost: %s", e)


async def update_panel() -> None:
    global panel_message, _panel_view, _last_panel_state_signature, _last_panel_edit_at

    if repost_lock is None:
        return

    need_repost = False

    while True:
        async with repost_lock:
            if panel_message is None:
                need_repost = True
                break

            next_signature = _build_panel_state_signature()
            if next_signature == _last_panel_state_signature:
                return

            remaining = PANEL_EDIT_MIN_INTERVAL_SECONDS - (time.monotonic() - _last_panel_edit_at)

        # Do not hold the repost lock while throttling. Other state changes or a
        # panel replacement can continue, and the signature is checked again.
        if remaining > 0:
            await asyncio.sleep(remaining)
            continue

        async with repost_lock:
            if panel_message is None:
                need_repost = True
                break

            next_signature = _build_panel_state_signature()
            if next_signature == _last_panel_state_signature:
                return

            try:
                # Rebuild the view on every panel edit because the layout changes
                # between show mode and stream mode.
                _panel_view = ui.MainControlView().sync_state()
                synced_view = _panel_view

                if core.PANEL_HIDDEN:
                    async def edit_hidden_panel():
                        await panel_message.edit(
                            view=synced_view,
                            embed=None,
                            attachments=[],
                        )

                    await _with_discord_retries("edit hidden TV panel", edit_hidden_panel)
                else:
                    async def edit_visible_panel():
                        await panel_message.edit(
                            view=synced_view,
                            embed=ui.build_embed(),
                        )

                    await _with_discord_retries("edit TV panel", edit_visible_panel)

                _last_panel_state_signature = next_signature
                _last_panel_edit_at = time.monotonic()
                return
            except discord.NotFound:
                core.log.info("Panel message not found during update — reposting")
                panel_message = None
                _panel_view = None
                _last_panel_state_signature = None
                need_repost = True
                break
            except discord.HTTPException as e:
                core.log.warning("update_panel HTTP error: %s", e)
                return

    if need_repost:
        try:
            channel = await get_tv_channel()
            await repost_panel(channel)
        except Exception as e:
            core.log.warning("update_panel: could not repost missing panel: %s", e)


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


async def online_catalog_watchdog() -> None:
    while True:
        try:
            changed = await asyncio.to_thread(core.online_catalog.catalog.refresh)
            if changed:
                core.log.info("Online catalog refreshed: %d episodes", len(core.online_catalog.catalog.episodes()))
                await update_panel()
        except Exception as exc:
            core.log.warning("Online catalog refresh failed; using saved catalog: %s", exc)
        await asyncio.sleep(86400)


async def library_watchdog() -> None:
    """Watch network/local library roots and refresh menus when they change.

    Network drives marked require_mount=True in libraries.json disappear from the
    show menus when the mount drops, then come back after the mount returns.
    """
    while True:
        await asyncio.sleep(max(10.0, float(getattr(core, "LIBRARY_AUTO_REFRESH_SECONDS", 60.0))))
        try:
            refreshed = await asyncio.to_thread(core.refresh_libraries_if_changed, "auto")
            if refreshed:
                await update_panel()
        except Exception as e:
            core.log.warning("[Library Watchdog] Could not refresh TV libraries: %s", e, exc_info=True)


def _load_interrupted_episode(state: dict) -> None:
    core.tv.resume_show_name = state.get("resume_show_name") or None
    core.tv.resume_episode_index = state.get("resume_episode_index", 0)
    core.tv.resume_episode_path = state.get("resume_episode_path")
    core.tv.resume_position_ms = state.get("resume_position_ms", 0)
    core.tv.resume_shuffle_mode = state.get("resume_shuffle_mode", core.SHUFFLE_OFF)


async def _restore_stream_state(state: dict) -> None:
    core.tv.resume_online_episode = state.get("resume_online_episode")
    core.tv.shuffle_mode = state.get("shuffle_mode", core.SHUFFLE_OFF)
    _load_interrupted_episode(state)
    if state.get("gf3_show"):
        if core.GF3_ENABLED:
            await core.tv._play_queue_item(state["gf3_show"])
        else:
            await core.tv.stop_everything(clear_queue_items=False)
        return
    context = state.get("online_episode")
    if context:
        if state.get("online_continuation_paused"):
            ep = core.online_catalog.catalog.get(context["episode_id"])
            core.tv.begin_stream_loading(core.online_catalog.SHOW_NAME, core.online_catalog.display(ep), ep.get("url", ""), core.STREAM_SOURCE_YOUTUBE, context)
            core.tv.online_continuation_paused = True
            core.save_state(core.tv)
            core.tv.last_error = "Online playback was paused after an error. Select an episode or press Next to continue."
            return
        await core.tv.play_online_episode(context, position_ms=state.get("position_ms", 0), trigger="restore")
        return
    stream_category = state.get("stream_category", "")
    stream_name = state.get("stream_name", "")
    stream_original_url = state.get("stream_original_url", "")
    stream_url = state.get("stream_url", "")
    stream_source_type = state.get("stream_source_type", "")
    replay = state.get("gf2_replay")

    stream = core.get_stream_by_name(stream_category, stream_name) if stream_category and stream_name else None

    restore_category = stream_category or core.USER_STREAMS_CATEGORY
    restore_name = stream_name or (stream.get("name") if stream else "Restored Stream")
    restore_url = stream_original_url or stream_url or (stream.get("url") if stream else "")
    restore_source_type = stream_source_type or (stream.get("source_type", "") if stream else "")

    if restore_name and restore_url:
        if core.rumble_media.handles(restore_url):
            try:
                playback = await core.tv.start_rumble(restore_category, restore_name, restore_url, gf2_replay=replay)
            except core.rumble_media.RumbleError as exc:
                core.log.warning("Saved Rumble playback could not be restored: %s", exc)
                return
            core.tv.log_rumble_start(restore_category, restore_name, restore_url, playback, "restore")
            return

        try:
            async with core.player_lock:
                await asyncio.to_thread(
                    core.tv.play_stream,
                    restore_category,
                    restore_name,
                    restore_url,
                    restore_source_type,
                    gf2_replay=replay,
                )
        except Exception as e:
            if restore_source_type == core.STREAM_SOURCE_YOUTUBE and core.is_youtube_auth_error(e):
                core.tv.last_error = None
                core.log.warning(
                    "YouTube startup restore skipped: authentication / PO Token required"
                )
                return
            raise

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


async def _restore_show_state(state: dict, shows: dict) -> None:
    show_name = state.get("show")
    episode_index = state.get("episode", 0)
    position_ms = state.get("position_ms", 0)
    saved_shuffle_mode = state.get("shuffle_mode", core.SHUFFLE_OFF)

    if show_name and show_name == state.get("resume_show_name") and state.get("resume_episode_path"):
        _load_interrupted_episode(state)
        await core.tv._resume_previous_local_video()
        return

    if not show_name or show_name not in shows:
        core.tv.shuffle_mode = saved_shuffle_mode
        return

    episodes = shows[show_name]
    episode_index = max(0, min(episode_index, len(episodes) - 1))

    async with core.player_lock:
        core.tv.shuffle_mode = saved_shuffle_mode
        core.tv.load_show(show_name, episodes, start_index=episode_index)

    if position_ms > 0:
        core.tv.restore_position(position_ms)

    core.log_history(
        show_name,
        episodes[episode_index].stem,
        episode_index,
        "restore",
        user="Auto",
    )


@bot.event
async def on_ready() -> None:
    global repost_lock, _ready_called, _ready_initializing
    global _watchdog_task, _library_watchdog_task

    if _ready_called or _ready_initializing:
        return

    _ready_initializing = True
    try:
        repost_lock = asyncio.Lock()

        core.log.info("Logged in as %s (%s)", bot.user, bot.user.id)

        wire_modules()
        core.tv._loop = asyncio.get_running_loop()

        core.log.info("Loading TV libraries off the Discord event loop")
        await asyncio.to_thread(core.load_shows_cache)
        await asyncio.to_thread(core.load_streams_cache)
        await asyncio.to_thread(core.load_queue)
        try:
            await asyncio.to_thread(core.recover_stremio)
        except Exception:
            core.log.exception("Stremio recovery failed")
        core.schedule_prefetch_for_existing_queue()

        try:
            ytdlp_status = core.get_ytdlp_runtime_status()
            core.log.info(
                "yt-dlp runtime: %s · bgutil POT provider package: %s",
                ytdlp_status.get("version", "unknown"),
                ytdlp_status.get("pot_provider_version", "not-detected"),
            )
        except Exception as e:
            core.log.debug("Could not read yt-dlp runtime/provider status: %s", e)

        channel = None
        try:
            channel = await get_tv_channel()
        except discord.HTTPException as e:
            core.log.warning("TV channel is not available yet. Panel will retry from watchdog: %s", e)

        state = core.load_state()
        core.tv.last_local_episode = state.get("last_local_episode")
        try:
            core.apply_tv_settings(state.get("volume", core.VLC_DEFAULT_VOLUME))
        except OSError:
            core.log.warning("Could not persist migrated TV settings", exc_info=True)
        shows = core.get_shows()

        core.PANEL_HIDDEN = state.get("panel_hidden", False)
        if hasattr(core, "apply_introdb_skip_state"):
            core.apply_introdb_skip_state(state)
        elif "introdb_skip_enabled" in state:
            core.set_introdb_skip_enabled(bool(state.get("introdb_skip_enabled")))

        try:
            if state.get("media_kind", core.MEDIA_KIND_SHOW) == core.MEDIA_KIND_STREAM:
                await _restore_stream_state(state)
            else:
                await _restore_show_state(state, shows)
        except Exception as e:
            core.tv.last_error = f"Startup restore failed: {e}"
            core.log.error("Could not restore saved playback state: %s", e)

        if channel is not None:
            await repost_panel(channel)

        if _watchdog_task is None or _watchdog_task.done():
            _watchdog_task = _create_background_task(playback_watchdog(), "playback-watchdog")

        if (
            bool(getattr(core, "LIBRARY_AUTO_REFRESH_ENABLED", True))
            and (_library_watchdog_task is None or _library_watchdog_task.done())
        ):
            _library_watchdog_task = _create_background_task(library_watchdog(), "library-watchdog")

        _create_background_task(online_catalog_watchdog(), "online-catalog-watchdog")
        overlays = Overlays(core.tv.overlay_snapshot, lambda: core.settings, status=core.tv.set_youtube_feature_status)
        _create_background_task(overlays.run(), "social-overlays")
        if browser_requests.webhook_ids and channel is not None:
            permissions = channel.permissions_for(channel.guild.me)
            if not permissions.manage_messages:
                core.log.warning("GF requests require Manage Messages in the TV channel.")
        _ready_called = True
    except Exception:
        core.log.exception("TV bot startup failed; a later Discord ready event may retry initialization")
        raise
    finally:
        _ready_initializing = False


async def _debounced_panel_repost(channel) -> None:
    await asyncio.sleep(0.75)
    try:
        await repost_panel(channel)
        core.log.info("Panel reposted successfully")
    except Exception as e:
        core.log.error("Could not repost panel after chat message: %s", e, exc_info=True)


async def _handle_browser_request(message: discord.Message, request_id: str, url: str | None, *, gf2: bool = False, gf3: bool = False) -> None:
    age = (discord.utils.utcnow() - message.created_at).total_seconds()
    accepted = browser_requests.accept(message.webhook_id, request_id, age, gf2=gf2 or gf3)
    try:
        await _with_discord_retries("delete GF request", message.delete)
    except discord.NotFound:
        return
    except discord.HTTPException:
        core.log.exception("Could not delete GF request %s. Check Manage Messages.", message.id)
        return

    if not accepted or not _ready_called or _shutdown_started:
        return

    if gf3:
        show = core.gf3_show.submission(message.content)
        if show is None:
            return
        else:
            await ui.submit_gf3_show(*show)
        await update_panel()
        return

    if gf2 and message.content.lstrip().startswith("{"):
        movie = core.movie_submission(message.content)
        if movie is None:
            core.log.warning("Rejected invalid GF2 movie request %s", request_id)
            return
        try:
            core.save_movie(movie, message.id)
        except (OSError, ValueError, TypeError):
            core.log.exception("Could not save Stremio movie")
        try:
            await ui.submit_movie(movie)
        except Exception:
            core.log.warning("Could not play Stremio movie")
            core.tv.last_error = "Could not play the submitted movie."
            await update_panel()
        return

    if url is None:
        core.tv.last_error = "GF2 requires one HTTP or HTTPS video URL."
        await update_panel()
        return

    try:
        youtube_url = canonical_youtube_share(url) if gf2 else url
        replay = {"gf2_replay": core.gf2_media.default_replay(url)} if gf2 else {}
        if youtube_url:
            result = await ui.submit_browser_video(youtube_url, "GF browser", **replay)
        else:
            source_type = core.gf2_media.source_type(url)
            result = await ui.submit_browser_video(url, "GF share", source_type=source_type, **replay)
        core.log.info("GF request %s: %s", request_id, result)
    except Exception:
        core.log.warning("Could not play GF request %s", request_id)
        if gf2 and not core.tv.last_error:
            core.tv.last_error = "Could not play the shared video."
            await update_panel()


@bot.event
async def on_message(message: discord.Message) -> None:
    global _panel_repost_debounce_task

    if bot.user is not None and message.author.id == bot.user.id:
        return

    if message.channel.id == core.TV_CHANNEL_ID:
        request = browser_requests.match(message.webhook_id, message.author.name)
        if request is not None:
            await _handle_browser_request(message, *request)
            return

        if intents.message_content:
            if core.GF3_ENABLED:
                request_id = browser_requests.match_gf3_id(message.webhook_id, message.author.name)
                if request_id is not None:
                    await _handle_browser_request(message, request_id, None, gf3=True)
                    return
            request_id = browser_requests.match_gf2_id(message.webhook_id, message.author.name)
            if request_id is not None:
                await _handle_browser_request(message, request_id, gf2_http_url(message.content), gf2=True)
                return

        core.log.info("Message in TV channel from %s, scheduling panel repost", message.author.name)

        if _panel_repost_debounce_task is not None and not _panel_repost_debounce_task.done():
            _panel_repost_debounce_task.cancel()

        _panel_repost_debounce_task = _create_background_task(
            _debounced_panel_repost(message.channel),
            "panel-repost-debounce",
        )


@bot.event
async def on_error(event: str, *args, **kwargs) -> None:
    core.log.exception("Unhandled Discord event error in %s", event)


def main() -> None:
    if not core.BOT_TOKEN:
        raise RuntimeError(
            "Set TV_BOT_TOKEN in the private .env beside bot.py."

        )

    bot.run(core.BOT_TOKEN)


if __name__ == "__main__":
    main()
