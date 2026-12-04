# Discord TV Bot 9.0.2

## Playback recovery, clean shutdown, and resilient YouTube extraction

This patch hardens long-running installations: local playback can recover from bad files, Discord panel replacement is safer, shutdown releases resources, and yt-dlp work is bounded and observable.

### Highlights

- Retry a failed local episode once, then skip it without entering an error loop.
- Ignore duplicate or stale VLC callbacks from media the user already left.
- Save state and close browser, karaoke, background tasks, and VLC cleanly at shutdown.
- Keep the current Discord panel until its replacement has been sent successfully.
- Debounce panel reposts and load library/stream caches without blocking startup.
- Serialize yt-dlp processes, add bounded metadata caching, report auth status, and try private cookie fallback after Android VR failures.
- Restore stream state more safely and recover JSON data from backups when possible.

### Upgrade notes

- This earlier snapshot was corrected from the old local name `9.0.3` to `9.0.2`; a later, distinct build now uses 9.0.3.
- No Discord token, cookies, personal state, or compiled Python cache is included.
- If YouTube requires authentication, create your own private `yt/cookies.txt`. Rotate it if it has ever been published.
- Back up JSON state/config files before replacing an older installation.

### Install and run

1. Install Python 3.11, VLC/libVLC, and the platform packages documented for your OS.
2. Run `python -m pip install -r requirements.txt`.
3. Configure `libraries.json` if present, then set `TV_BOT_TOKEN`, `TV_CHANNEL_ID`, and optional integration variables.
4. Run `run_bot.bat` on Windows or `run_bot.sh` on Linux.
