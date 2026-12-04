# Discord TV Bot 7.2.0

## Better Spotify timing and stream controls

This release synchronizes Spotify progress with detected audio, keeps Discord progress moving, and makes adding a stream while another stream is active explicit.

### Highlights

- Start Spotify progress and auto-stop timing from real audio detection.
- Choose Play Now or Play in Queue when adding a stream.
- Refresh stream progress on the Discord panel every five seconds.
- Load lyrics and album art into an already-open karaoke window.
- Clean up temporary menus, old-panel notices, and replay messages automatically.
- Fix early/late Spotify timing, frozen stream timestamps, and stale lyric updates.

### Upgrade notes

- Compatible with 7.1.0 state and queue files.
- Keep your loopback audio device configured for the most accurate Spotify timing; the bot falls back to timer-based progress when detection is unavailable.
- Supply your own `yt/cookies.txt` only if YouTube requires authentication. Do not publish it.

### Install and run

1. Install Python 3.11 and VLC/libVLC.
2. Run `python -m pip install -r requirements.txt`.
3. Set `TV_BOT_TOKEN`, `TV_CHANNEL_ID`, and `TV_SHOWS_PATH`.
4. Start `run_bot.bat`.
