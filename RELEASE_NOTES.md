# Discord TV Bot 7.2.3

## Cookie fallback after Android VR failures

This patch makes YouTube extraction more resilient by trying the local cookie file after any failed Android VR attempt, including timeouts and empty output.

### Fixed

- Run cookie fallback for timeout, non-zero exit, empty output, and sign-in failures.
- Preserve the original Android VR failure alongside the fallback error for useful logs.
- Apply the same fallback behavior to metadata, playlist, and playable-URL resolution.

### Upgrade notes

- Drop-in update for 7.2.2; no state migration is required.
- No cookie file is included. If required, export your own Netscape-format cookies to `yt/cookies.txt` and never upload or share them.

### Install and run

Install with `python -m pip install -r requirements.txt`, set `TV_BOT_TOKEN` and `TV_CHANNEL_ID`, then launch `run_bot.bat`.
