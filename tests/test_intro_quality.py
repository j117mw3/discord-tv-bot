from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import sys
import intro_fallback_runtime as rt

class Reasons(TestCase):
    def setUp(self):
        self.d = TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.f = Path(self.d.name)/"fixture.mkv"
        self.f.write_bytes(b"placeholder")
        self.mark={"intro":{"start":31.25,"end":117.75,"support":3,"confidence":.9776}}
        mod=patch.dict(sys.modules,{"episode_fallback":SimpleNamespace(load_markers=lambda *_:self.mark)})
        mod.start()
        self.addCleanup(mod.stop)

    def assess(self, markers):
        return rt.read(self.f,1_400_000,markers,lambda _:True,report_conflicts=True)

    def test_bumper_conflict_is_visible_but_never_auto(self):
        rule=[{"type":"intro","start_ms":0,"end_ms":9000}]
        self.assertEqual(rt.read(self.f,1_400_000,rule,lambda _:True),[])
        [found]=self.assess(rule)
        self.assertEqual(found["assessment"],"different_segment_than_external")
        self.assertTrue(found["recommendation_only"])
        with patch.dict("os.environ",{"TV_INTRO_FINDER_MODE":"auto"}):
            self.assertIsNone(rt.seek_target(found,31300,1_400_000,1_400_000,False))

    def test_partial_overlap_not_treated_as_full_boundary(self):
        self.mark["intro"].update(start=5.5,end=24.5)
        [found]=self.assess([{"type":"intro","start_ms":0,"end_ms":32000}])
        self.assertEqual(found["assessment"],"overlap_different_boundaries")
        self.assertTrue(found["recommendation_only"])

    def test_aligned_intro_remains_diagnostic_when_external_exists(self):
        self.mark["intro"].update(start=.75,end=31.5)
        [found]=self.assess([{"type":"intro","start_ms":0,"end_ms":31783}])
        self.assertEqual(found["assessment"],"aligned_with_external")
        self.assertTrue(found["recommendation_only"])

    def test_short_range_report_not_skip(self):
        self.mark["intro"].update(start=42,end=53.25)
        [found]=self.assess([])
        self.assertEqual(found["assessment"],"short_audio_range")
        self.assertTrue(found["recommendation_only"])

    def test_competing_recap_never_laundered_to_local_intro(self):
        [found]=self.assess([{"type":"recap","start_ms":10_000,"end_ms":50_000}])
        self.assertEqual(found["assessment"],"overlaps_other_external_marker")
        self.assertTrue(found["recommendation_only"])

    def test_new_report_does_not_invent_low_confidence_match(self):
        self.mark["intro"]["confidence"]=.89
        self.assertEqual(self.assess([]),[])
