# Discord TV Bot 8.0.0

## Windows and Linux runtime support

Version 8 introduces a platform abstraction so the bot can run on Linux as well as Windows. It keeps the Windows Edge workflow and adds Firefox-based Spotify playback, Linux audio-device discovery, and Linux VLC focus handling.

### Highlights

- Run on Linux with `run_bot.sh`, Firefox, PipeWire/PulseAudio monitor inputs, and VLC.
- Use a dedicated Firefox profile for Spotify login and controlled cleanup.
- Detect platform-specific default show paths and browser labels.
- Bring VLC forward with Windows APIs or Linux `wmctrl`/`xdotool` fallbacks.
- Improve cross-platform karaoke window, audio-device, and process handling.
- Include a Linux setup guide and a real pip `requirements.txt`.

### Breaking/upgrade notes

- This is a major release because launcher, browser, audio, and window-management behavior now depends on the host OS.
- Windows defaults to `C:\\Shows`; Linux defaults to `~/Videos`. Override with `TV_SHOWS_PATH`.
- Linux Spotify users must sign in once through the dedicated Firefox profile.
- No Discord token or YouTube cookie file is bundled. Set `TV_BOT_TOKEN` and `TV_CHANNEL_ID` yourself and keep any `yt/cookies.txt` private.

### Install and run

- Windows: install Python 3.11 and VLC, run `python -m pip install -r requirements.txt`, set `TV_BOT_TOKEN` and `TV_CHANNEL_ID`, then run `run_bot.bat`.
- Linux: follow `LINUX_SETUP.txt`, export `TV_BOT_TOKEN` and `TV_CHANNEL_ID`, then run `chmod +x run_bot.sh && ./run_bot.sh`.
