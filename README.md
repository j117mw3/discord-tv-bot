# Discord TV Bot 9.2.0

Sanitized public source package. Private setup and playback data are not included.

## What is included

- Discord control panel, VLC playback, queue and bookmark logic, local/network libraries,
  YouTube and Spotify support, Rumble, and the GF browser extension (1.2.3).
- 9.1.3 GF playback fixes and the follow-on English audio and subtitle controls.
- New **Streams → Stremio** browsing for saved shows, seasons and full playlists. The bot
  keeps playlist sequence and can reconstruct the saved list from that installation's
  own playback state, queue and history. A fresh copy has no existing playlists.
- Native loudness-filter source and license, plus the unchanged previously published Linux binary.
  Build for your VLC/Linux version if the existing binary is not compatible.
- The public Hell's Kitchen catalog seed with YouTube and TVmaze attribution.

## Configure a fresh installation

Use a separate private runtime directory. Install Python, the workspace virtual environment,
VLC/LibVLC and FFmpeg for your platform; pip dependencies are in requirements.txt. See
LINUX_SETUP.txt for Linux prerequisites. Set TV_BOT_TOKEN, TV_GUILD_ID and TV_CHANNEL_ID
privately in the environment before starting. This snapshot does not auto-load .env.example.
Make private copies of the example JSON files with their .example suffix removed as needed.

GF browser submissions require GOONFLIX_WEBHOOK_IDS. Configure the webhook in the public extension popup; the value stays in your browser.
Stremio/GF3 requires GOONFLIX_GF3_ENABLED=1 and GOONFLIX_GF3_BASE_URL (a HTTPS service API
base without an episode token, credentials, or query). Set GOONFLIX_GF2_DIRECT_HOST to the
bare hostname used for direct Stremio shares if applicable. Optional social overlay service
settings are listed in .env.example; the server-side companion is not included.

No active settings, Discord credentials, private media endpoints, cookies, session tokens,
watch history, queue, user profiles, playback caches, packaged ZIPs or compiled files are included.
Use an existing deployment's private configuration only locally. This copy does not upload anything.
