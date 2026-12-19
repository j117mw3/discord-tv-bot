from pathlib import Path
import ast
import asyncio
import contextlib
import json
import os
import tempfile
import unittest
from unittest import mock
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import audio_tracks
import browser_requests
import gf2_media
import gf3_show
import tv_overlays
import tv_settings

class Snapshot(unittest.TestCase):
    def test_unset_webhook_denies_unknown(self):
        with mock.patch.dict(os.environ, {"GOONFLIX_WEBHOOK_IDS": ""}):
            requests = browser_requests.BrowserRequests.from_environment()
        self.assertEqual(requests.webhook_ids, set())
        self.assertIsNone(requests.match_gf3_id(12345, "GF3_" + "a"*32))

    def test_private_webhook_id_is_opt_in(self):
        with mock.patch.dict(os.environ, {"GOONFLIX_WEBHOOK_IDS":" 12345, 54321 "}):
            requests = browser_requests.BrowserRequests.from_environment()
        self.assertEqual(requests.match_gf3_id(12345, "GF3_" + "a"*32), "a"*32)
        self.assertIsNone(requests.match_gf3_id(42, "GF3_" + "a"*32))

    def test_direct_host_separate_from_video_extension(self):
        with mock.patch.dict(os.environ, {"GOONFLIX_GF2_DIRECT_HOST": ""}):
            self.assertEqual(gf2_media.source_type("https://example.invalid/list"), gf2_media.SOCIAL)
            self.assertEqual(gf2_media.source_type("https://example.invalid/file.mp4"), gf2_media.DIRECT)
        with mock.patch.dict(os.environ, {"GOONFLIX_GF2_DIRECT_HOST": "MEDIA.EXAMPLE.INVALID"}):
            self.assertEqual(gf2_media.source_type("https://media.example.invalid/list"), gf2_media.DIRECT)
            self.assertEqual(gf2_media.source_type("https://other.example.invalid/list"), gf2_media.SOCIAL)

    def test_unconfigured_or_invalid_gf3_never_opens_connection(self):
        for base in ("", "http://example.invalid", "https://example.invalid?unsafe=query"):
            with mock.patch.object(gf3_show, "BASE", base), mock.patch.object(gf3_show.aiohttp, "ClientSession") as client:
                with self.assertRaises(gf3_show.ShowError):
                    asyncio.run(gf3_show.request("fixture-token", "current"))
                client.assert_not_called()

    def test_public_gf3_submission_and_progress_shape(self):
        raw = json.dumps({"v": 1, "token": "fixture-token", "title": "Example"})
        self.assertEqual(gf3_show.submission(raw), ("fixture-token", "Example"))
        self.assertIsNone(gf3_show.submission(json.dumps({"v": 1, "token": "a/b", "title": "Example"})))
        session = gf3_show.Session("fixture-token", "Example", episode={"season": 1, "episode": 2})
        self.assertEqual(session.progress(12), {"season":1,"episode":2,"position_ms":12,"sequence":1})

    def test_overlay_disabled_in_unconfigured_snapshot(self):
        with mock.patch.dict(os.environ, {"GOONFLIX_OVERLAY_URL": "", "GOONFLIX_TWITCH_RELAY_HOST": ""}):
            overlay = tv_overlays.Overlays(lambda: None, tv_settings.Settings, display=object())
            self.assertEqual(overlay.endpoint, "")
            self.assertIsNone(tv_overlays.source_for("https://media.example.invalid/live/"+"a"*32+".m3u8", {}, tv_settings.Settings(live_chat=True)))

    def test_settings_and_english_selection(self):
        settings = tv_settings.Settings.load({"subtitles":True,"stream_volume":800})
        self.assertTrue(settings.english_audio)
        self.assertTrue(settings.subtitles)
        self.assertEqual(settings.stream_volume, 200)
        choices = [audio_tracks.AudioTrack(42, "fr", "French"), audio_tracks.AudioTrack(8, "eng", "English")]
        self.assertEqual(audio_tracks.choose_english(choices, 42).id, 8)

    def test_stremio_index_recovery_and_sequences(self):
        tree = ast.parse((ROOT/"core.py").read_text(encoding="utf-8"))
        names = {"stremio_rows","remember_show","recover_stremio","stremio_progress"}
        nodes = [n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
        self.assertEqual(len(nodes), 4)
        import re, time, unicodedata
        with tempfile.TemporaryDirectory() as d:
            def read(name, default):
                p = Path(d)/name
                return json.loads(p.read_text()) if p.is_file() else default
            def write(name, obj):
                (Path(d)/name).write_text(json.dumps(obj), encoding="utf-8")
            gl = dict(gf3_show=gf3_show, re=re,time=time,unicodedata=unicodedata,
                STREMIO_FILE="stremio.json",STATE_FILE="state.json",QUEUE_FILE="queue.json",HISTORY_FILE="history.json",
                _read_json_file=read,_atomic_write_json=write,_json_lock_for=lambda _:contextlib.nullcontext())
            exec(compile(ast.Module(body=nodes,type_ignores=[]),"<stremio functions>","exec"),gl)
            write("state.json.bak", {"gf3_show":{"gf3_token":"seed-token","stream_name":"Example Show","sequence":7}})
            gl["recover_stremio"]()
            self.assertEqual(gl["stremio_rows"]()["example show"]["sequence"],7)
            self.assertEqual(gl["stremio_progress"]("seed-token",4),7)
            self.assertEqual(gl["stremio_progress"]("seed-token",12),12)
            self.assertEqual(gl["stremio_progress"]("seed-token",3,expired=True),12)
            self.assertTrue(gl["stremio_rows"]()["example show"]["expired"])
    def test_extension_is_unconfigured(self):
        code = (ROOT/"goonflix-extension/background.js").read_text()
        self.assertIn('api.storage.local.get("goonflixWebhookUrl")',code)
        self.assertNotIn("const DEFAULT_WEBHOOK",code)

if __name__ == "__main__":
    unittest.main(verbosity=2)
