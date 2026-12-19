from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import ast
import asyncio
import logging
import tempfile
import unittest
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import intro_fallback_runtime as rt

class Runtime(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory()
        self.media=Path(self.d.name)/"fixture.mkv"
        self.media.write_bytes(b"synthetic")
        self.fixture={
            "intro":{"start":150,"end":210,"support":2,"confidence":.97},
            "credits":{"start":1100,"end":1180,"support":2,"confidence":.95},
        }
        self.mod=patch.dict(sys.modules,{"episode_fallback":SimpleNamespace(load_markers=lambda *_:self.fixture)})
        self.mod.start()
        self.addCleanup(self.mod.stop)
        self.addCleanup(self.d.cleanup)

    def read(self, external=(), enabled=lambda _:True):
        return rt.read(self.media,1_200_000,list(external),enabled)

    def test_external_intro_wins_but_local_credits_available(self):
        marker={"type":"intro","start_ms":2000,"end_ms":90_000}
        self.assertEqual([m["type"] for m in self.read([marker])],["credits"])
        marker["end_ms"]=None
        self.assertEqual([m["type"] for m in self.read([marker])],["intro","credits"])

    def test_external_credits_without_end_remains_authoritative(self):
        self.assertEqual([m["type"] for m in self.read([{"type":"credits","start_ms":1_100_000}])],["intro"])

    def test_never_overlaps_external_recap_or_preview(self):
        recap={"type":"recap","start_ms":149_000,"end_ms":166_000}
        preview={"type":"preview","start_ms":1_170_000,"end_ms":1_200_000}
        self.assertEqual(self.read([recap,preview]),[])

    def test_rejects_stale_untrusted_or_out_of_bounds(self):
        self.fixture["intro"]["support"]=True
        self.fixture["credits"]["end"]=1201
        self.assertEqual(self.read(),[])
        self.fixture["intro"]["support"]=2
        marker=self.read()[0]
        self.media.write_bytes(b"new fixture media")
        self.assertFalse(rt.still_current(self.media,marker))

    def test_near_onset_only_report_only_and_within_credits(self):
        marker=self.read()[0]
        credits=self.read()[1]
        for mode,now,length,nav,expected in [
          ("report",150_100,1_200_000,False,None),("auto",150_100,1_200_000,False,210_000),
          ("auto",150_100,1_200_000,True,None),("auto",170_000,1_200_000,False,None),
          ("auto",150_100,1_201_001,False,None),("off",150_100,1_200_000,False,None)]:
            with self.subTest(mode=mode,now=now,length=length,nav=nav):
                with patch.dict("os.environ", {"TV_INTRO_FINDER_MODE":mode}):
                    self.assertEqual(rt.seek_target(marker,now,length,1_200_000,nav),expected)
                    self.assertIsNone(rt.seek_target(credits,1_100_100,length,1_200_000,nav))

    def test_low_confidence_malformed_and_disabled(self):
        self.fixture["intro"]["confidence"]=float("nan")
        self.fixture["credits"]["confidence"]=.89
        self.assertEqual(self.read(),[])
        self.fixture["intro"]["confidence"]=.97
        self.assertEqual(self.read(enabled=lambda k:k!="intro"),[])


class MergedRealMedia(unittest.TestCase):
    def test_real_index_flows_into_playback_without_decoding(self):
        from test_episode_fallback import DetectorTests, TOOLS, ef
        if not TOOLS:
            self.skipTest("local FFmpeg/FFprobe/NumPy required")
        helper=DetectorTests()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        intro,outro=helper.motif(41,18),helper.motif(88,17)
        a=helper.episode("target",1,(9,intro),(92,outro))
        b=helper.episode("peer-a",2,(13,intro*.75),(95,outro),encode="flac")
        c=helper.episode("peer-b",3,(17,intro),(88,outro))
        marker=ef.index_episode(a,[b,c],helper.cache,media_root=helper.root)
        self.assertEqual(set(marker),{"intro","credits"},marker)
        with patch.object(ef.subprocess,"run",side_effect=AssertionError("playback cannot start decoder")):
            with patch.dict("os.environ",{"TV_INTRO_FINDER_MODE":"auto","TV_INTRO_FINDER_CACHE":str(helper.cache)}):
                rows=rt.read(a,115_000,[],lambda _:True)
                self.assertEqual([x["type"] for x in rows],["intro","credits"],marker)
                self.assertAlmostEqual(rows[0]["start_ms"],9000,delta=800)
                self.assertEqual(rt.seek_target(rows[0],rows[0]["start_ms"]+100,115_000,115_000,False),rows[0]["end_ms"])
                self.assertIsNone(rt.seek_target(rows[1],rows[1]["start_ms"]+100,115_000,115_000,False))
                self.assertEqual([x["type"] for x in rt.read(a,115_000,[{"type":"intro","start_ms":9000,"end_ms":27000}],lambda _:True)],["credits"])

if __name__=="__main__":
    unittest.main(verbosity=2)
