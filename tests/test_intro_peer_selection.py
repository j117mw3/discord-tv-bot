from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import episode_fallback as ef

class Peers(TestCase):
    def test_nearby_same_season_and_cut_ambiguity(self):
        with TemporaryDirectory() as tmp:
            d=Path(tmp)
            names=["Example S01E03","Example S01E01","Example S01E02","Example S01E04",
                   "Example S01E04 alternate","Example S01E05","Example S01E06",
                   "Example S02E02","Another Show S01E04","Example S01E07-E08","Example S01E50"]
            for name in names:(d/(name+".mkv")).write_bytes(b"fixture")
            found=ef.select_peers(d/"Example S01E03.mkv",d)
            self.assertEqual([x.stem for x in found], ["Example S01E02","Example S01E05","Example S01E01","Example S01E06"])

    def test_unnumbered_or_multi_episode_rejected_for_auto(self):
        with TemporaryDirectory() as tmp:
            d=Path(tmp)
            for name in ("Episode without identification.mkv","Example S01E02 S01E03.mkv"):
                f=d/name
                f.write_bytes(b"fixture")
                with self.assertRaisesRegex(ValueError,"single numbered episode"):
                    ef.select_peers(f,d)

    def test_auto_abstains_before_decode_with_single_peer(self):
        with TemporaryDirectory() as tmp:
            d=Path(tmp)
            a,b=(d/("Example S01E0"+str(i)+".mkv") for i in (1,2))
            for f in (a,b):f.write_bytes(b"fixture")
            diag={}
            self.assertEqual(ef.index_episode(a,None,d/"out.json",media_root=d,ffmpeg="not-installed",diagnostics=diag),{})
            self.assertEqual(diag["result"],"insufficient_unambiguous_siblings")

    def test_explicit_alternate_cut_never_adds_episode_vote(self):
        with TemporaryDirectory() as tmp:
            d=Path(tmp)
            a,b,c=(d/(name+".mkv") for name in ("Example S01E01","Example S01E02","Example S01E02 alternate"))
            for f in (a,b,c):f.write_bytes(b"fixture")
            diag={}
            self.assertEqual(ef.index_episode(a,[b,c],d/"out.json",media_root=d,ffmpeg="not-installed",diagnostics=diag),{})
            self.assertEqual(diag["result"],"insufficient_independent_files")
