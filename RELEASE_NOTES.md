# Discord TV Bot 7.2.1

## Safer YouTube playlists and Play Next

This maintenance release reduces unnecessary yt-dlp work, preserves playlist metadata, and adds a true Play Next action without interrupting the current item.

### Highlights

- Save YouTube playlists in the dedicated `YT-Playlists` category with duplicate detection.
- Choose Play Now, Play Next, or Add to Queue.
- Preserve playlist and album ordering when moving items next.
- Reuse playlist metadata during playback and cap YouTube selection at 1080p.
- Resolve Spotify short links and improve early audio detection for lyrics.
- Prevent playlist URLs from falling through as broken single-video requests.
- Disable background YouTube URL prefetch by default to reduce authentication bursts.

### Upgrade notes

- Compatible with 7.2.0 data files.
- Existing saved streams remain valid; newly saved playlist URLs are normalized.
- If YouTube requests sign-in, add your own Netscape-format `yt/cookies.txt` locally and keep it private.

### Install and run

Install with `python -m pip install -r requirements.txt`, set `TV_BOT_TOKEN` and `TV_CHANNEL_ID`, then launch `run_bot.bat`.
