# Automatic English audio selection

Installed October 28, 2026. Restart the bot on its Linux computer to activate this update.

Each local-library file receives an English audio preference. At playback, the bot checks VLC’s embedded audio tracks for up to approximately 10 seconds, using track language tags first and explicit English/ENG labels when language metadata is unknown. It selects the actual VLC track ID, preferring dialogue over tracks labeled commentary or audio description. Equally suitable current English audio is retained. If English cannot be identified or VLC rejects selection, playback keeps its existing audio selection.

The check runs on initial playback and every media change, including automatic episode transitions. It covers Next/Previous, shuffle, queued files, history replay, restore and resumed shows through the shared file playback path. Work runs off the Discord event loop and is invalidated on media changes, stream switches and stops. A completed check does not repeatedly override manual audio choices when pausing/resuming.

The update does not scan the full library, modify media files, attach sidecar audio files, change subtitles or volume, or inspect YouTube/Spotify/direct-stream audio paths. A file without an embedded English dub cannot gain one through this change.

Validation: 71 automated tests passed (23 English-audio tests and the existing 48-test online-show regression suite). Real LibVLC 3.0.20 fixture playback selected the English dub on track 3 over default Japanese and English commentary, then automatically advanced to another file and selected its dub on track 2. The native reader uses the correct LibVLC 3 union layout and releases metadata arrays and acquired media references. Python syntax checks passed. These local native tests do not constitute a remote Linux playback acceptance test.

After restarting, play a known dual-audio anime file on the bot computer and verify the English dub, then use Next or allow an automatic transition. Logs contain [Audio] Selected English track, English already selected, or Keeping existing audio.

Rollback: stop the bot, restore core.py from the accompanying timestamped Backupd/english-audio-* backup folder, and restart. audio_tracks.py can remain unused. No runtime state, queue, history, cookies or library settings need restoring.
