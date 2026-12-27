# Discord TV Bot 9.2.2

Control VLC playback on a host computer from Discord. Browse local shows, manage queues and use optional YouTube, Spotify and stream integrations.

## Setup

1. Install Python 3.11 or newer, VLC matching your Python architecture and FFmpeg. Linux audio builds may need PortAudio development headers, Tk and a desktop session.
2. Create a Discord bot, enable Message Content Intent and invite it to your server with access to the target channel. Use Discord Developer Mode to copy the server and channel IDs.
3. Run the commands for your operating system from this folder. Copy the template only on first setup.

### Windows PowerShell

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
~~~

### Linux

~~~sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
install -m 600 .env.example .env
~~~

## Configure and start

Edit **.env** beside bot.py. Set TV_BOT_TOKEN, GUILD_ID, TV_CHANNEL_ID and TV_SHOWS_PATH. Use an absolute media path. Double-quoted values use JSON escapes. Forward slashes work for Windows paths. Nonempty process variables take priority.

For multiple roots, create a private libraries.json file and set the corresponding variables in .env.

~~~json
{"libraries":[{"name":"Shows","path":"${TV_LIBRARY_1_PATH}","enabled":true}]}
~~~

Run **run_bot.bat** on Windows or **bash run_bot.sh** on Linux. The host needs access to the desktop where VLC plays.

## Optional integrations

- Set GOONFLIX_WEBHOOK_IDS to comma-separated webhook IDs. Configure your own service endpoints before enabling GF3 or overlays. Private services and the browser extension are separate.
- Set YOUTUBE_PLAYLIST_IDS to space-separated IDs. The cookie filename is relative to yt/ or can be an absolute path. Use a dedicated browser profile for Spotify.
- Configure your own streams in private Streams.json. The bot can save playlist additions there. To override a saved URL, use TV_STREAM_ followed by the first 12 uppercase hexadecimal digits of the SHA-256 of its original UTF-8 URL as the variable name in .env.
- Supply your own intro lookup and TV guide endpoints. The optional native VLC plugin must be built separately using native/Makefile.

Keep credentials, cookies, media libraries and generated state outside version control. RELEASE_MANIFEST.json lists SHA-256 checksums of distributed files except itself.
