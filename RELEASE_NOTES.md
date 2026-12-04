# Discord TV Bot 8.1.0

## Multiple libraries and network storage

This release replaces the single show root with a configurable library list suitable for local disks, SMB/NAS mounts, and remote-backed media.

### Highlights

- Copy `libraries.example.json` to `libraries.json`, then configure multiple named libraries or use environment variables.
- Enable or disable individual libraries without changing code.
- Mark network libraries with `require_mount` so an unavailable mount is not treated as an empty library.
- Map scanned media to a `playback_url_base` when files should play through HTTP instead of the mounted path.
- Refresh library availability in the background and keep show identity stable across roots.
- Improve UI labels and counts for multi-library browsing.

### Upgrade notes

- Existing `TV_SHOWS_PATH` configurations continue to work as a fallback.
- Review `libraries.json` before launch and remove example paths that do not belong to your system.
- State files are compatible with 8.0.0, but shows moved between roots may be rediscovered under their configured library.

### Install and run

Install with `python -m pip install -r requirements.txt`, copy and configure `libraries.example.json`, set `TV_BOT_TOKEN` and `TV_CHANNEL_ID`, then run the Windows or Linux launcher.
