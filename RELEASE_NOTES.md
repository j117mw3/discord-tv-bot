# Discord TV Bot 7.2.2

## YouTube authentication cooldown fix

This patch prevents a successful Android VR yt-dlp attempt from incorrectly activating the authentication cooldown.

### Fixed

- Only real YouTube sign-in/authentication failures now start the cooldown.
- Successful playlist and stream resolutions clear stale authentication errors.
- Normal transient extraction failures no longer suppress later valid work unnecessarily.

### Upgrade notes

- Drop-in update for 7.2.1; no state migration is required.
- This release intentionally does not bundle `Streams.json`, so your existing stream catalog is not overwritten.
- Use only your own private `yt/cookies.txt` if cookie fallback is needed.

### Install and run

Install with `python -m pip install -r requirements.txt`, set `TV_BOT_TOKEN` and `TV_CHANNEL_ID`, then launch `run_bot.bat`.
