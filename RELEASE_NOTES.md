# Discord TV Bot 9.0.0

## Automatic intro and outro skipping with TheIntroDB

Version 9 adds episode matching and segment lookup through TheIntroDB, then monitors local playback and skips configured segments automatically.

### Highlights

- Match local show/season/episode names to external IDs using metadata, cached lookups, and fallbacks.
- Fetch intro, recap, credits, and preview segments from TheIntroDB.
- Cache positive and empty responses to reduce repeated API traffic.
- Toggle automatic segment skipping from the Discord show browser.
- Preserve the feature state in the normal bot state file.
- Continue to support multiple local, mounted, and HTTP-backed libraries from 8.1.0.

### Breaking/upgrade notes

- This folder was corrected from the old local name `9.0.1` to `9.0.0`; it is the first 9.x release.
- Set `THEINTRODB_API_KEY` if your TheIntroDB access requires a key. The bot still plays normally when lookup is unavailable.
- Automatic skips depend on accurate episode naming and database coverage; unmatched episodes are left untouched.
- Back up your state JSON before moving from 8.x.

### Install and run

Install with `python -m pip install -r requirements.txt`, copy `libraries.example.json` to `libraries.json`, set `TV_BOT_TOKEN`, `TV_CHANNEL_ID`, and any optional TheIntroDB variables, then run the appropriate launcher.
