"""Synthetic archive-only tests, no private episodes or network."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import episode_fallback as ef

try:
    import numpy as np
except ImportError:
    np = None

TOOLS = np is not None and bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

@unittest.skipUnless(TOOLS, "local FFmpeg, FFprobe, and NumPy required")
class DetectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = self.root / "markers.json"

    def motif(self, seed, seconds):
        rng = np.random.default_rng(seed)
        # Spectrally and temporally varied synthetic tones, not actual series audio.
        t = np.arange(ef.HOP) / ef.RATE
        blocks = []
        for _ in range(seconds * 4):
            freqs = rng.choice(np.arange(60, 1810, 20), 6, replace=False)
            blocks.append(sum(np.sin(2*np.pi*f*t) for f in freqs) / 14)
        return np.concatenate(blocks)

    def episode(self, name, seed, intro=None, outro=None, quiet=False, encode="pcm_s16le"):
        src = self.root / (name + ".mkv")
        audio = np.zeros(115 * ef.RATE) if quiet else self.motif(seed, 115)
        for pos, motif in (intro, outro):
            if motif is not None:
                audio[pos*ef.RATE:pos*ef.RATE+len(motif)] = motif
        subprocess.run(["ffmpeg", "-v", "error", "-f", "s16le", "-ar", str(ef.RATE),
                        "-ac", "1", "-i", "pipe:0", "-c:a", encode, str(src)],
                       input=(audio * 32767).astype("<i2").tobytes(),
                       check=True, stdout=subprocess.DEVNULL, timeout=8)
        return src

    def test_two_separate_peers_and_different_encodes(self):
        intro, outro = self.motif(41, 14), self.motif(88, 14)
        a = self.episode("a", 1, (9, intro), (92, outro))
        b = self.episode("b", 2, (13, intro*.75), (95, outro), encode="flac")
        c = self.episode("c", 3, (17, intro), (88, outro))
        result = ef.index_episode(a, [b,c], self.cache, media_root=self.root)
        self.assertEqual(set(result), {"intro", "credits"}, result)
        self.assertAlmostEqual(result["intro"]["start"], 9, delta=.8)
        self.assertAlmostEqual(result["intro"]["end"], 23, delta=.8)
        self.assertAlmostEqual(result["credits"]["end"], 106, delta=.8)
        self.assertTrue(result["credits"]["recommendation_only"])
        self.assertEqual(result["intro"]["support"], 2)
        with mock.patch.object(ef.subprocess, "run", side_effect=AssertionError("no decode")):
            self.assertEqual(ef.load_markers(self.cache, a), result)
        with b.open("ab") as f:
            f.write(b"x")
        self.assertEqual(ef.load_markers(self.cache, a), {})

    def test_duplicate_copy_never_counts_as_second_peer(self):
        theme = self.motif(51, 14)
        a = self.episode("a", 1, (9, theme), (0, None))
        b = self.episode("b", 2, (13, theme), (0, None))
        c = self.root / "copy.mkv"
        shutil.copyfile(b,c)
        self.assertEqual(ef.index_episode(a,[b,c],self.cache,media_root=self.root), {})

    def test_silence_and_two_distinct_recurring_regions_abstain(self):
        motif = self.motif(100, 9)
        a = self.episode("a",1,(3,motif),(19,motif))
        b = self.episode("b",2,(6,motif),(25,motif))
        c = self.episode("c",3,(7,motif),(27,motif),quiet=True)
        self.assertEqual(ef.index_episode(a,[b,c],self.cache,media_root=self.root), {})
        a = self.episode("silence1",1,(0,None),(0,None),quiet=True)
        b = self.episode("silence2",2,(0,None),(0,None),quiet=True)
        c = self.episode("silence3",3,(0,None),(0,None),quiet=True)
        self.assertEqual(ef.index_episode(a,[b,c],self.cache,media_root=self.root), {})

    def test_missing_decoder_and_invalid_root(self):
        a = self.episode("a",1,(0,None),(0,None),quiet=True)
        b = self.episode("b",2,(0,None),(0,None),quiet=True)
        c = self.episode("c",3,(0,None),(0,None),quiet=True)
        self.assertEqual(ef.load_markers(self.cache,a), {})
        with self.assertRaises(FileNotFoundError):
            ef.index_episode(a,[b,c],self.cache,media_root=self.root,ffmpeg="no-such-decoder")
        self.assertFalse(self.cache.exists())
        nested = self.root / "nested"
        nested.mkdir()
        with self.assertRaises(ValueError):
            ef.index_episode(a,[b,c],self.cache,media_root=nested)
        self.cache.write_text(json.dumps({"version": ef.VERSION, "records": {str(a): "bad"}}))
        self.assertEqual(ef.load_markers(self.cache,a), {})

if __name__ == "__main__":
    unittest.main()
