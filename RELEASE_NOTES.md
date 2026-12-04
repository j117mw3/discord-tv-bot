# Discord TV Bot 9.0.1

## Independent intro/outro controls and better episode matching

This patch makes the new 9.x segment system more practical and improves transitions between local shows and streams.

### Highlights

- Toggle intro and outro skipping independently; older master-toggle state is migrated automatically.
- Improve show-name matching when one source includes a release year and the other does not.
- Cache TVMaze episode data used as a matching fallback.
- Keep the existing VLC player when switching media modes to avoid audible volume ramps and unstable transitions.
- Restore queue browsing and Play Next behavior for stream items.
- Improve TheIntroDB status text and controls in the show browser.

### Upgrade notes

- This folder was corrected from the old local name `9.0.2` to `9.0.1`.
- Existing `introdb_skip_enabled` state migrates to both intro and outro settings on first load.
- Review bundled example stream/library configuration before replacing your own files.

### Install and run

Install with `python -m pip install -r requirements.txt`, set the required environment variables, then use `run_bot.bat` or `run_bot.sh`.

