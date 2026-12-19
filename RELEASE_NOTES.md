# 9.2.0 - Stremio Playlists, Playback Controls & Local Intro Finder

### Added

- **Stremio account browser:** Main Menu → Stream Categories → Stremio opens separate **Goonflix** and **Personal** lists. Personal playlists are sorted by account and show the owner beside the title. Goonflix doesn't repeat its name on every row. Same-title playlists from different accounts stay separate, and season, full-playlist and resume options remain available. Older items without an account tag appear as **Unknown account**.
- **Saved Stremio playlists:** Remembers submitted shows and seasons, retains their episode progress, and recovers supported playlist entries from saved state at startup. Reusing an already playing or queued playlist won't launch a duplicate.
- **GF2 replay controls:** Shared clips can replay once, loop, or play without repetition. Recognized short-form links default to one replay; ordinary shares don't loop by default.
- **Local IntroFinder:** Indexes recurring audio offline across same-season episodes. The existing Intro and Credits/Outro choices independently control the fallback. It only applies to the exact indexed local video when TheIntroDB explicitly has no information; any external marker, failed lookup, mismatched file, online playback or ambiguous audio prevents local auto-skip. Reported credits need reviewed boundaries before they can seek and never advance the episode. A brief title sequence can be explicitly reviewed too. See `INTRO_FINDER.md` for indexing, review and cache details.

### Changed

- **Playback handoff and recovery:** Saves the exact interrupted local episode path and playback position before starting a stream. Returning from a stream or restoring player state after a restart uses that saved episode rather than relying only on its position in the library list. GF2 replay state survives supported stream restores; GF3 bookmarks and next-episode behavior are retained.
- **English audio and subtitles:** Adds a persistent English Audio switch and improves matching of English media-track labels. English subtitles prefer supported embedded tracks and English-tagged local sidecars; attached tracks are tracked across player events and media changes instead of falling back to arbitrary non-English tracks.
- **Configuration is kept outside the release:** The browser extension still supports entering a webhook in its own popup. No private account defaults, runtime histories, tokens, cookies or media libraries are included.

## Required configuration

- Set `TV_BOT_TOKEN` and `TV_CHANNEL_ID` privately in the bot's environment. `TV_GUILD_ID` is optional.
- Set `TV_SHOWS_PATH` or create `libraries.json` from `libraries.example.json`.
- Install the Python dependencies and VLC. For local intro indexing, also install FFmpeg/FFprobe and index on the playback host. Point `TV_INTRO_FINDER_CACHE` at the same private cache if you do not use the default. Caches from earlier IntroFinder drafts need to be rebuilt.

## Optional integrations

- Configure `THEINTRODB_API_KEY` for TheIntroDB.
- Set `GOONFLIX_WEBHOOK_IDS` and use the browser extension's popup to configure its matching webhook. Keep those values private.
- Enable Stremio/GF3 with `GOONFLIX_GF3_ENABLED=1` and set `GOONFLIX_GF3_BASE_URL` to the trusted HTTPS show-service API base, with no query string or credentials. Set `GOONFLIX_GF2_DIRECT_HOST` for trusted direct shares if needed.
- Configure the optional GoONFLIX overlay endpoint, read token and relay host using the names in `.env.example`.

Local verification covers the skip policy, synthetic media and Stremio routing. This release does not include or alter any particular bot's live state.
