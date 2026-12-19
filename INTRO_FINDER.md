# IntroFinder in 9.2.0: local fallback controlled by Settings

These instructions apply to the public source bundle. Installing it does not migrate personal data.

## Playback

Use the existing Intro and Credits/Outro auto-skip controls independently (the existing
master auto-skip setting still applies). There is no new enable switch. Streams, CDN URLs,
audio-only files, and files outside managed filesystem libraries never use the fallback.

TheIntroDB remains authoritative. A local auto-skip requires a fresh exact-file 404 or
recognized successful empty result for the same show, numbered episode, duration, and
unchanged file revision. Any official marker (even for another type) blocks this fallback.
Failures, ambiguous metadata, and old empty records without file identity do not authorize a
skip. Older empty records may trigger one new lookup through the normal TheIntroDB path.

Intro matching still requires at least two independent sibling files and a similarity of
0.90 or better, never treats it as a probability, and must lie within the opening window.
An intro of 15 seconds or longer can qualify automatically after offline indexing. A
verified shorter intro (8–15 seconds) requires explicit review. An outro always requires
a viewer-confirmed credits-only interval of at least 15 seconds. The bot seeks only within
the approved credits range, never calls Next Episode for inferred credits, and leaves
everything after the approved endpoint untouched.

## Prepare a local index offline, before operating

Use Python, NumPy, FFmpeg and FFprobe on the playback host (or wherever the exact playback
paths are identical). On Linux, a managed filesystem path is supported; URLs and Windows
UNC paths are not. Index one episode at a time. Set TV_INTRO_FINDER_CACHE for the bot to the
same private cache location used below. Existing caches from .5 use v2 and need a v3 re-index.

    python episode_fallback.py --root "/path/to/show/season" --cache "/private/episode_fallback_cache.json" "/path/to/show/season/Example Show S01E03.mkv"

Omit the sibling filenames to choose nearby numbered same-season episodes automatically, or
append 2–4 known siblings after the target filename. Add --diagnostics to see why a sample
abstained. Use separate idle time for indexing. Playing media does not start a decoder
or scan the season. Do not run simultaneous index/review commands against the same cache.

Before approving credits, watch the cached range on that exact cut. Check that no episode
material is inside the interval and stop before any mid-credits/post-credits scene. Enter
the actual safe endpoints, inside the reported range, in seconds:

    python episode_fallback.py --root "/path/to/show/season" --cache "/private/episode_fallback_cache.json" --approve-credits START END "/path/to/show/season/Example Show S01E03.mkv"

Use --approve-intro instead for a verified brief opening; the same file-revision check applies.
Do not edit the cache by hand, publish it, or transfer it between different filesystem paths.
An edit of an episode, a supporting episode, or a fresh re-index invalidates prior approval.

The exact player path and duration are rechecked at seek time. Paused playback, recent
navigation, stale files, and resuming halfway through a segment won't trigger a jump.
Offline replays do not establish live Linux performance or compatibility with unknown
formats. No real-service request, bot restart, or live playback was performed in testing.
