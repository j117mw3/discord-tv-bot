# 9.1.0 - Goonflix GF3 whole-show playback

### Added

- Adds whole-show playback with server-side episode bookmarks and timestamp resume.

### Changed

- Keeps GF3 disabled until the receiving server accepts the GF3 request contract.
## Required configuration

- Set `TV_BOT_TOKEN` in the environment before starting the bot.
- Set `TV_CHANNEL_ID` to the Discord control channel.
- `TV_GUILD_ID` is optional.
- Set `TV_SHOWS_PATH` or create `libraries.json` from `libraries.example.json`.

## Optional integrations

- Set `THEINTRODB_API_KEY` to enable TheIntroDB integration.
- Set `GOONFLIX_WEBHOOK_IDS` to configure the server-side Goonflix request allowlist.
- Configure the browser extension webhook in its popup. The extension stores it in that browser.
