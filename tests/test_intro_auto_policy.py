import ast
import asyncio
from pathlib import Path
import logging
import tempfile
import threading
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import episode_fallback as ef
import intro_local_policy as lp
import introdb

ROOT=Path(__file__).resolve().parents[1]

class Auto(TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.media=self.root/"Example Show S01E01.mkv"
        self.peers=[self.root/f"Example Show S01E0{i}.mkv" for i in (2,3)]
        for f in [self.media,*self.peers]:f.write_bytes(b"fixture")
        self.cache=self.root/"audio.json"
        self.addCleanup(patch.stopall)
        patch.dict("os.environ",{"TV_INTRO_FINDER_CACHE":str(self.cache),"TV_INTRO_FINDER_MODE":"report"}).start()
        self.key="imdb:tt0000001:s1:e1:d1200000"
        self.episode={"season":1,"episode":1}
        self.identity=lp.request_identity(self.media,"Example Show",self.episode,self.key,1200000)
        self.lookup={"segments":[],"source":"theintrodb","cache_key":self.key,"episode":self.episode,
            "reason":"no_segments","negative_evidence":{"identity":self.identity,"status":200}}
        stamps=[ef._stamp(f) for f in self.peers]
        self.record={"file":ef._stamp(self.media),"duration":1200,"video_media":True,
            "markers":{"intro":{"start":20,"end":45,"confidence":.96,"peers":stamps},
            "credits":{"start":1110,"end":1145,"confidence":.98,"peers":stamps}}}
        self.save()

    def save(self):
        ef._save(self.cache,str(self.media),self.record)

    def auto(self, enabled=lambda _:True, lookup=None, mrl=None, roots=None):
        return lp.automatic_markers(self.media,roots if roots is not None else [self.root],mrl or self.media.as_uri(),
              "Example Show",1200000,self.lookup if lookup is None else lookup,enabled)

    def test_independent_toggles_no_hidden_mode_switch(self):
        self.assertEqual([m["type"] for m in self.auto()],["intro"])
        self.assertEqual(self.auto(lambda k:k=="credits"),[])
        ef.approve_credits(self.cache,self.media,self.root,1113,1140)
        self.assertEqual([m["type"] for m in self.auto(lambda k:k=="credits")],["credits"])
        self.assertEqual([m["type"] for m in self.auto(lambda k:k=="intro")],["intro"])
        self.assertEqual(self.auto(lambda _:False),[])

    def test_cached_status_http_404_and_failure_paths(self):
        for reason,status,segments in [("not_found",404,[]),("api_error_503",503,[]),
                  ("no_valid_ids",0,[]),("ok",200,[{"type":"recap"}]),("not_found",404,[{"type":"credits"}])]:
            lookup={**self.lookup,"reason":reason,"segments":segments,
                    "negative_evidence":{"identity":self.identity,"status":status}}
            self.assertEqual(bool(self.auto(lookup=lookup)),reason=="not_found" and not segments)
        for bad in [{}, {"credits":[{}]}, {"intro":None}]:
            self.assertFalse(lp.empty_status(200,bad,[]))
        self.assertTrue(lp.empty_status(200,{"intro":[],"credits":[]},[]))
        self.assertFalse(self.auto(lookup={k:v for k,v in self.lookup.items() if k!="negative_evidence"}))
        self.assertFalse(self.auto(lookup={**self.lookup,"episode":{"season":1,"episode":2}}))

    def test_local_managed_exact_playing_revision(self):
        self.assertFalse(self.auto(mrl="https://example.invalid/episode.mkv"))
        self.assertFalse(self.auto(roots=[self.root/"unrelated"]))
        self.assertFalse(self.auto(mrl=self.peers[0].as_uri()))
        m=self.auto()[0]
        self.media.write_bytes(b"fresh edit")
        self.assertFalse(self.auto())
        self.assertFalse(lp.still_eligible(self.media,[self.root],self.media.as_uri(),m))

    def test_review_can_approve_short_confirmed_intro(self):
        self.record["markers"]["intro"].update(start=20,end=31.25)
        self.save()
        self.assertFalse(self.auto())
        ef.approve_range(self.cache,self.media,self.root,20,31.25,"intro")
        marker=self.auto()[0]
        self.assertTrue(marker["reviewed"])
        self.assertEqual(lp.seek_target(marker,20010,1200000,1200000,False),31250)

    def test_audio_only_and_unreviewed_outro_never_skip(self):
        self.record["video_media"]=False
        self.save()
        self.assertFalse(self.auto())
        with self.assertRaises(ValueError):
            ef.approve_credits(self.cache,self.media,self.root,1113,1140)
        self.record["video_media"]=True
        self.save()
        with self.assertRaises(ValueError):
            ef.approve_credits(self.cache,self.media,self.root,1109,1140)
        ef.approve_credits(self.cache,self.media,self.root,1113,1140)
        marker=self.auto(lambda k:k=="credits")[0]
        self.assertEqual(lp.seek_target(marker,1113200,1200000,1200000,False),1140000)
        self.assertIsNone(lp.seek_target(marker,1113200,1200000,1200000,True))
        self.peers[0].write_bytes(b"changed")
        self.assertFalse(self.auto())

    def test_lookup_saves_fresh_negative_and_reuses_only_exact_proof(self):
        seg=self.root/"external.json"
        with patch.object(introdb,"SEGMENT_CACHE_FILE",seg), patch.object(introdb,"get_show_ids",return_value={"imdb_id":"tt0000001"}), patch.object(introdb,"_fetch_theintrodb_segments",return_value=(200,{"intro":[],"credits":[]},"")) as fetch:
            args=("Example Show",self.media,[],0,1200000)
            first=introdb.get_segments_for_episode(*args)
            self.assertTrue(lp.current_absence(first,self.identity))
            self.assertTrue(introdb.get_segments_for_episode(*args)["cached"])
            self.assertEqual(fetch.call_count,1)
            self.media.write_bytes(b"replaced fixture")
            fetch.return_value=(502,{},"")
            self.assertFalse(introdb.get_segments_for_episode(*args).get("negative_evidence"))
            self.assertEqual(fetch.call_count,2)

    def test_actual_monitor_settings_generation_and_playback(self):
        tree=ast.parse((ROOT/"core.py").read_text(encoding="utf-8"))
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="TVPlayer")
        node=next(n for n in cls.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="_introdb_skip_loop")
        ef.approve_credits(self.cache,self.media,self.root,1113,1140)
        async def run(choice, active=True, online=False):
            o=SimpleNamespace(player=SimpleNamespace(),generation=True,_vlc_lock=threading.RLock(),
                _introdb_skipped_segment_keys=set(),current_online_episode=online)
            o.player.get_media=lambda:SimpleNamespace(get_mrl=self.media.as_uri)
            o._introdb_same_episode=lambda *_:o.generation
            o.get_length_ms=lambda:1200000
            o.get_time_ms=lambda:20020 if choice=="intro" else 1113020
            o.is_paused=lambda:False
            o.nav_guard_active=lambda:False
            o._introdb_segment_enabled=lambda k:k==choice
            o.next_episode=lambda:self.fail("local evidence advanced the episode")
            touched=[]
            o.player.set_time=lambda n:(touched.append(n),setattr(o,"generation",False))
            async def update():pass
            def final_guard(*_):
                if not active:o.generation=False
                return active
            gl=dict(Path=Path,List=list,introdb_tools=SimpleNamespace(get_segments_for_episode=lambda *_:self.lookup),intro_local_policy=lp,asyncio=asyncio,TV_LIBRARY_ROOTS=[{"path":self.root}],
                   log=logging.getLogger(__name__),format_ms=str,player_lock=asyncio.Lock(),
                   INTRODB_POLL_INTERVAL=0,INTRODB_MIN_SEGMENT_MS=1000,INTRODB_SEEK_PAST_MS=250,save_state=lambda _:None,_update_panel_safe=update)
            exec(compile(ast.Module(body=[node],type_ignores=[]),"<monitor>","exec"),gl)
            with patch.object(lp,"still_eligible",side_effect=final_guard,wraps=lp.still_eligible):
                await asyncio.wait_for(gl["_introdb_skip_loop"](o,1,"Example Show",self.media,[self.media],0),1)
            return touched
        self.assertEqual(asyncio.run(run("intro")),[45000])
        self.assertEqual(asyncio.run(run("credits")),[1140000])
        self.assertEqual(asyncio.run(run("off")),[])
        self.assertEqual(asyncio.run(run("intro",active=False)),[])
        self.assertEqual(asyncio.run(run("credits",online=True)),[])
