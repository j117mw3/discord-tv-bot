# Goonflix Settings and overlays

## Mini PC

- Leave the running bot on its usual launch workflow. Install this update during a playback break.
- The X11 desktop helper uses Tk, wmctrl, xprop, xrandr, libX11 and libXext. Keep desktop capture pointed at the display where VLC plays. An OBS window capture of VLC alone will omit the separately drawn overlay.
- With Subtitles enabled, YouTube video playback fetches one English WebVTT file and attaches it separately to VLC. Creator captions have priority over YouTube-generated captions. The panel reports loading, unavailable captions, or a fetch error without blocking playback.
- YouTube Shorts comments try the share-server endpoint first. If it fails, the bot uses yt-dlp to fetch top-level comments on the mini PC. A successful empty server response takes priority. The panel shows the live result for the current Short.
- Supply GOONFLIX_OVERLAY_TOKEN privately and configure GOONFLIX_OVERLAY_URL with the HTTPS share-service origin (or local HTTP at 127.0.0.1 for testing). Set GOONFLIX_TWITCH_RELAY_HOST to the bare public relay hostname to enable matching live chat links.
- The supplied Linux x86-64 plugin was tested with VLC 3 in the lab. The mini PC's exact VLC version still needs a host check. To rebuild for that host, use VLC 3 plugin headers matching its installed VLC and libebur128 development headers. On Debian-based systems these are usually libvlccore-dev and libebur128-dev. Run make -C native. The bot loads the resulting native/libgoonflix_loudness_plugin.so automatically at startup. A build placed elsewhere can be selected with GOONFLIX_VLC_PLUGIN_DIR. If the plugin or dependencies are unavailable, stream playback uses native VLC volume up to 100% and Settings reports the missing capability.
- Test the TV and a remote viewer simultaneously. Use a short clip with known comments, then an authorized Twitch stream. Check OBS rendering/encoding stats, focus, chat delay, pausing, backward seeking, subtitles, and A/V sync. Measure stream output at 100% and 200% with low-level audio before accepting the boost on this host.

## Share-server companion

The optional share-server companion is a separate deployment and is not included in this snapshot. Configure its read and admin credentials in its own process environment; never store them in this repo.

- Configure YOUTUBE_DATA_API_KEY for the YouTube Data API.
- Configure TWITCH_CLIENT_ID and TWITCH_CHAT_USER_TOKEN for an authorized Twitch user with user:read:chat. Optionally provide TWITCH_CHAT_REFRESH_TOKEN and TWITCH_CLIENT_SECRET for in-process refresh. Keep renewed credentials in the service manager across restarts. Refresh tokens and access tokens must remain private.
- Forward /overlays/ to the companion over HTTPS through the existing share-server proxy. Disable proxy buffering for chat responses and use a read timeout over 35 seconds. Leave /internal/ on loopback.
- When the relay issues or renews a Twitch /live/<32-hex-id>.m3u8 share, its server code calls PUT /internal/overlays/shares/<32-hex-id> with the admin Bearer token and JSON {"url":"https://www.twitch.tv/channel","expires_at":1770000000}. Use the real UTC Unix expiration from the relay. An accepted registration returns 204. Existing share links need their original URL registered by the relay.
- The bot reads GET /overlays/youtube/<video-id>/comments and GET /overlays/chat/<share-id>/events with the read Bearer token. The chat response is Server-Sent Events. Requests use the existing GF1 and GF2 video links as identifiers.
- Launch the companion and verify both routes using authorized test media before enabling the overlay options. The relay integration point belongs in the existing share server, whose source is not included here.
