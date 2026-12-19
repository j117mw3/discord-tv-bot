# Hell’s Kitchen online shows update

The bot runs directly from the Python source. No executable build is needed: the bot runs Python source.

After restarting the bot, open Browse Shows → Hell's Kitchen → Season → Episode. The online entry takes precedence over matching local show names. Downloaded media remains on disk. Episodes missing from the official YouTube playlists remain visible as unavailable. The seed has 25 seasons, 381 aired episodes and 336 official video mappings.

The online catalog refreshes in the background when due at startup and every 24 hours. It uses only public metadata; browsing uses cached data. Metadata errors retain saved data. Video URLs are resolved at playback using the existing YouTube player, FFmpeg remux and yt-dlp fallback. No episode media is stored. Existing credentials, cookies and player configuration remain in place.

Selecting an episode starts it immediately. Queue mode and history replay while busy queue a stable episode ID. Next honors existing queued items before continuing through available episodes; Previous moves to the previous available episode. Temporary streams resume the online episode or continuation. Reaching the final available episode stops without looping. Network/authentication failures pause automatic continuation rather than draining the catalog or queue. Use Browse Shows to retry an episode, or Next to move on. Local shuffle behavior remains unchanged; the online show continues in chronological order. Online uploads do not use automatic intro/outro skipping.

Validation: 48 isolated tests passed; Python syntax compiled. Every mapped video passed individual metadata checks. Three representative episodes decoded audio/video, including the existing 403 fallback. See HELLS_KITCHEN_COVERAGE.md and validation evidence in the local staging folder.

After your restart, verify: show/season/episode navigation; S01E01 audio/video; Next/Previous; a queued episode; automatic episode transition; one local show; and any Spotify/direct streams you normally use. These remote checks have not been performed by the updater.

Rollback: exit the bot; restore core.py, ui.py and bot.py from the timestamped Backupd/online-shows-* backup folder; then restart. The original application does not import online_catalog.py and ignores the additional catalog files, so they can remain during rollback. Existing state fields are backward compatible. Do not overwrite your runtime state, queue, history, cookies or library configuration with copies from a package.

Episode guide attribution: TVmaze, CC BY-SA, https://www.tvmaze.com/shows/253/hells-kitchen . Video source: official Hell's Kitchen YouTube channel, https://www.youtube.com/@hellskitchen .
