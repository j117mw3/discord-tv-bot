# Discord TV Bot 9.0.3

## YouTube transport and library discovery hardening

This release adds recovery paths for signed YouTube media URLs that yt-dlp can resolve but VLC cannot open directly, while making large and irregular show libraries easier to scan reliably.

### Highlights

- Pass yt-dlp's User-Agent and referrer context to VLC for signed media requests.
- Remux split YouTube video/audio with FFmpeg and expose the combined stream to VLC through a temporary localhost bridge.
- Fall back to an yt-dlp-managed stdout bridge when GoogleVideo URLs return 403 or direct remux fails.
- Retry one fresh YouTube resolve when playback fails before it actually starts.
- Detect YouTube authentication/PO-token failures during startup restore and continue booting instead of blocking the bot.
- Improve show-name canonicalization, generic container-folder discovery, episode deduplication, and ordering across multiple libraries.
- Keep stream volume stable and expose more useful yt-dlp/runtime diagnostics.

### Upgrade notes

- This is the current release and follows 9.0.2 without renumbering.
- FFmpeg must be installed and available on `PATH` for split-format remuxing and the strongest YouTube fallback path.
- No Discord token, cookie file, personal stream catalog, library configuration, state, or Python cache is included.
- Copy `libraries.example.json` to `libraries.json` and `Streams.example.json` to `Streams.json` only when starting a new configuration.
- If YouTube requires authentication, create your own private Netscape-format `yt/cookies.txt`; never upload it.

### Install and run

1. Install Python 3.11, VLC/libVLC, FFmpeg, and the platform packages required by your OS.
2. Run `python -m pip install -r requirements.txt`.
3. Configure the optional example JSON files, then set `TV_BOT_TOKEN`, `TV_CHANNEL_ID`, and optional integration variables.
4. Run `run_bot.bat` on Windows or `run_bot.sh` on Linux.
