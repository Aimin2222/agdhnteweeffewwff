"""NVENC export tests: probe, policy, fallback, manifest compatibility.

Real NVENC encoding cannot run on this VM (no NVIDIA GPU), so the
NVENC success path is mocked: media.probe_nvenc is patched to report
a GPU, and media.call is wrapped so an NVENC encode call actually
runs the equivalent libx264 encode. The mock proves the policy,
fallback, row recording and manifest logic; real NVENC speed and
quality are PC batch-test items.
"""
from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

from montage_studio import media
from montage_studio.direction import validate_style
from montage_studio.planner import PlanError
from montage_studio.production import produce, revise, _key, _json_read, _sha
from montage_studio.production_render import ENCODE, ENCODE_NVENC, render_checked, render_segment, resolve_encoder
from montage_studio.desktop import project_from_fields
from test_montage_studio_preview import EVENTS, BEATS, plan, pulses


NVENC_HEAD=["-c:v","h264_nvenc","-preset","p5","-tune","hq","-rc","vbr","-cq","18","-b:v","0","-maxrate","50M","-bufsize","100M"]
LIBX264_HEAD=["-c:v","libx264","-preset","fast","-crf","16"]


def swap_nvenc_to_libx264(args):
    """Rewrite an NVENC encode call as the equivalent libx264 call.

    Simulates a successful NVENC encode on a machine with no GPU: the
    NVENC codec head is replaced by the libx264 head and the real
    FFmpeg runs, producing a real H.264 file. The recorded encoder
    stays "h264_nvenc" (the mock proves the recording logic, not the
    actual codec).
    """
    args=[str(a) for a in args]
    for i in range(len(args)-len(NVENC_HEAD)+1):
        if args[i:i+len(NVENC_HEAD)]==NVENC_HEAD:
            return args[:i]+LIBX264_HEAD+args[i+len(NVENC_HEAD):]
    return args


def nvenc_success_call(real_call):
    """A media.call replacement that pretends NVENC works."""
    def fake(*args,**kwargs):
        return real_call(swap_nvenc_to_libx264(args[0]),*args[1:],**kwargs)
    return fake


def nvenc_fail_call(real_call):
    """A media.call replacement that fails every NVENC encode."""
    def fake(*args,**kwargs):
        if "h264_nvenc" in [str(a) for a in args[0]]:
            raise media.MediaError("fake NVENC failure")
        return real_call(*args,**kwargs)
    return fake


def always_fail_call(real_call):
    """A media.call replacement that fails every encode."""
    def fake(*args,**kwargs):
        raise media.MediaError("fake encode failure")
    return fake


class ProbeTests(unittest.TestCase):
    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()

    def test_probe_on_no_gpu_machine_fails_with_reason(self):
        # This VM's FFmpeg lists h264_nvenc but has no GPU: the real
        # probe must fail (not lie), with a reason for the user.
        ok,reason=media.probe_nvenc("ffmpeg")
        self.assertFalse(ok)
        self.assertTrue(reason)

    def test_probe_result_is_cached(self):
        first=media.probe_nvenc("ffmpeg")
        second=media.probe_nvenc("ffmpeg")
        self.assertEqual(first,second)
        self.assertEqual(len(media._NVENC_PROBE_CACHE),1)

    def test_probe_no_nvenc_in_encoder_list(self):
        class R:
            returncode=0
            stdout=b"encoders:\n V....D libx264 libx264 H.264\n"
            stderr=b""
        with patch("montage_studio.media.subprocess.run",return_value=R()):
            ok,reason=media.probe_nvenc("ffmpeg")
        self.assertFalse(ok)
        self.assertIn("一覧",reason)


class ResolveEncoderTests(unittest.TestCase):
    def test_cpu_never_probes(self):
        with patch("montage_studio.media.probe_nvenc",
                   side_effect=AssertionError("cpu must not probe")):
            self.assertEqual(resolve_encoder("cpu","ffmpeg"),("libx264",""))

    def test_auto_falls_back_on_no_gpu(self):
        with patch("montage_studio.media.probe_nvenc",return_value=(False,"no gpu")):
            self.assertEqual(resolve_encoder("auto","ffmpeg"),("libx264","no gpu"))

    def test_nvenc_explicit_raises_on_no_gpu(self):
        with patch("montage_studio.media.probe_nvenc",return_value=(False,"no gpu")):
            with self.assertRaises(PlanError):
                resolve_encoder("nvenc","ffmpeg")

    def test_auto_and_nvenc_use_nvenc_when_probe_ok(self):
        with patch("montage_studio.media.probe_nvenc",return_value=(True,"")):
            self.assertEqual(resolve_encoder("auto","ffmpeg"),("h264_nvenc",""))
            self.assertEqual(resolve_encoder("nvenc","ffmpeg"),("h264_nvenc",""))

    def test_unknown_policy_raises(self):
        with self.assertRaises(PlanError):
            resolve_encoder("bogus","ffmpeg")


class EncodeArgsTests(unittest.TestCase):
    def test_encode_nvenc_head(self):
        self.assertEqual(ENCODE_NVENC[:16],NVENC_HEAD)

    def test_encode_nvenc_tail_matches_libx264(self):
        # Only the codec head differs; the tail (threads / pix_fmt /
        # GOP / audio) is identical to ENCODE.
        self.assertEqual(ENCODE_NVENC[16:],ENCODE[6:])

    def test_encode_libx264_unchanged(self):
        self.assertEqual(ENCODE[:6],["-c:v","libx264","-preset","fast","-crf","16"])


class RenderCheckedTests(unittest.TestCase):
    _counter=0

    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(prefix="ac nvenc render ")
        cls.root=Path(cls.tmp.name);cls.ff,cls.fp=media.tools()
        cls.video=cls.root/"recording.mp4"
        media.call([cls.ff,"-v","error","-f","lavfi","-i","testsrc2=size=640x360:rate=60:duration=9",
                    "-f","lavfi","-i","sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v","libx264","-preset","ultrafast","-threads","3","-c:a","aac","-shortest",cls.video])
        cls.plan=plan()
        cls.shot=cls.plan["shots"][0]
        cls.style={"style":"cinematic","grade":0.28,"accent":0.7}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()
        type(self)._counter+=1
        self.n=type(self)._counter

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()

    def _render(self,encoder_policy="auto",**kw):
        return render_checked(self.video,self.shot,self.root,f"seg{self.n}.mov",
                              self.ff,self.fp,self.style,encoder_policy=encoder_policy,**kw)

    def test_cpu_policy_uses_libx264(self):
        row=self._render(encoder_policy="cpu")
        self.assertEqual(row["encoder"],"libx264")
        self.assertFalse(row["encoder_fallback"])

    def test_auto_on_no_gpu_falls_back_to_libx264(self):
        row=self._render(encoder_policy="auto")
        self.assertEqual(row["encoder"],"libx264")
        self.assertFalse(row["encoder_fallback"])

    def test_nvenc_explicit_raises_on_no_gpu_before_render(self):
        with self.assertRaises(PlanError):
            self._render(encoder_policy="nvenc")
        self.assertFalse((self.root/f"seg{self.n}.mov").exists())

    def test_mocked_nvenc_success(self):
        with patch("montage_studio.media.probe_nvenc",return_value=(True,"")), \
             patch("montage_studio.media.call",nvenc_success_call(media.call)):
            row=self._render(encoder_policy="auto")
        self.assertEqual(row["encoder"],"h264_nvenc")
        self.assertFalse(row["encoder_fallback"])

    def test_nvenc_failure_retries_with_libx264(self):
        with patch("montage_studio.media.probe_nvenc",return_value=(True,"")), \
             patch("montage_studio.media.call",nvenc_fail_call(media.call)):
            row=self._render(encoder_policy="auto")
        self.assertEqual(row["encoder"],"libx264")
        self.assertTrue(row["encoder_fallback"])

    def test_both_encoders_fail_raises(self):
        with patch("montage_studio.media.probe_nvenc",return_value=(True,"")), \
             patch("montage_studio.media.call",always_fail_call(media.call)):
            with self.assertRaises(media.MediaError):
                self._render(encoder_policy="auto")

    def test_draft_stays_libx264_and_never_probes(self):
        # Draft ignores the policy entirely: even an explicit "nvenc"
        # must not probe (the mock raises if it is called).
        with patch("montage_studio.media.probe_nvenc",
                   side_effect=AssertionError("draft must not probe")):
            row=render_checked(self.video,self.shot,self.root,"draft.mov",
                               self.ff,self.fp,self.style,draft=True,encoder_policy="nvenc")
        self.assertEqual(row["encoder"],"libx264")
        self.assertFalse(row["encoder_fallback"])

    def test_render_segment_unknown_encoder_raises(self):
        with self.assertRaises(media.MediaError):
            render_segment(self.video,self.shot,self.root/"bad.mov",
                           self.ff,self.style,encoder="bogus")


class ProduceTests(unittest.TestCase):
    _counter=0

    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(prefix="ac nvenc produce ")
        cls.root=Path(cls.tmp.name);cls.ff,cls.fp=media.tools()
        cls.video=cls.root/"recording.mp4";cls.music=cls.root/"music.wav";cls.events=cls.root/"events.json"
        media.call([cls.ff,"-v","error","-f","lavfi","-i","testsrc2=size=640x360:rate=60:duration=9",
                    "-f","lavfi","-i","sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v","libx264","-preset","ultrafast","-threads","3","-c:a","aac","-shortest",cls.video])
        with wave.open(str(cls.music),"wb") as w:
            w.setnchannels(1);w.setsampwidth(2);w.setframerate(48000)
            w.writeframes((pulses(48000)*32767).astype("<i2").tobytes())
        cls.events.write_text(json.dumps({"complete":True,"length":9,"events":EVENTS}),encoding="utf-8")
        cls.base={"schema":"AC_MONTAGE_PROJECT_V1","recording":str(cls.video),"music":str(cls.music),
                  "events_json":str(cls.events),"player_aliases":["Owner"],
                  "sync":dict(match0=0,video0=0,match1=8,video1=8),
                  "beats":BEATS,"music_duration":10}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()

    def _project(self,policy):
        p=copy.deepcopy(self.base)
        p["encoder_policy"]=policy
        return p

    def _out(self):
        # A class counter, not a count of existing files: a failed
        # produce leaves its .autocine dir behind without an .mp4,
        # so counting .mp4 files would reuse a taken name.
        type(self)._counter+=1
        return self.root/f"out{type(self)._counter}.mp4"

    def _revision_instruction(self,manifest):
        s=_json_read(manifest)["plan"]["shots"][1]
        return f"0:{s['output_start']/60+.02:05.2f} のエフェクトを減らす"

    def test_produce_auto_on_no_gpu_uses_libx264(self):
        out=self._out()
        result=produce(self._project("auto"),out,self.ff,self.fp,instruction="疾走感")
        self.assertEqual(result["status"],"PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(all(result["qa"]["checks"].values()))
        self.assertEqual(result["qa"]["video_encoder"],"libx264")
        self.assertEqual(result["qa"]["encoder_policy"],"auto")
        self.assertTrue(result["qa"].get("encoder_probe_reason"))
        self.assertEqual(result["qa"]["encoder_fallback_segments"],[])
        manifest=_json_read(result["manifest"])
        self.assertEqual(manifest["engine"]["encoder_policy"],"auto")
        self.assertEqual(manifest["engine"]["encoder"],"libx264")
        self.assertTrue(all(r["encoder"]=="libx264" for r in manifest["segments"]))
        self.assertTrue(all(r["encoder_fallback"] is False for r in manifest["segments"]))

    def test_produce_cpu_policy_uses_libx264(self):
        out=self._out()
        result=produce(self._project("cpu"),out,self.ff,self.fp,instruction="疾走感")
        self.assertEqual(result["qa"]["video_encoder"],"libx264")
        manifest=_json_read(result["manifest"])
        self.assertEqual(manifest["engine"]["encoder"],"libx264")

    def test_produce_nvenc_explicit_raises_before_render(self):
        out=self._out()
        with self.assertRaises(PlanError):
            produce(self._project("nvenc"),out,self.ff,self.fp,instruction="疾走感")
        self.assertFalse(out.exists())

    def test_produce_mocked_nvenc(self):
        out=self._out()
        with patch("montage_studio.media.probe_nvenc",return_value=(True,"")), \
             patch("montage_studio.media.call",nvenc_success_call(media.call)):
            result=produce(self._project("auto"),out,self.ff,self.fp,instruction="疾走感")
        self.assertEqual(result["qa"]["video_encoder"],"h264_nvenc")
        manifest=_json_read(result["manifest"])
        self.assertEqual(manifest["engine"]["encoder"],"h264_nvenc")
        self.assertTrue(all(r["encoder"]=="h264_nvenc" for r in manifest["segments"]))

    def test_revise_reuses_segment_with_same_encoder(self):
        out=self._out()
        result=produce(self._project("auto"),out,self.ff,self.fp,instruction="疾走感")
        manifest=Path(result["manifest"])
        new=revise(manifest,self._out(),None,None,self.ff,self.fp,
                   instruction=self._revision_instruction(manifest),preset="clean")
        self.assertEqual(new["qa"]["reused_segments"],1)
        newer=_json_read(new["manifest"])
        self.assertTrue(newer["segments"][0]["reused"])
        self.assertEqual(newer["segments"][0]["encoder"],"libx264")
        self.assertEqual(newer["engine"]["encoder"],"libx264")

    def test_revise_rerenders_when_encoder_changes(self):
        # Parent was produced with (mocked) NVENC; the revise runs with
        # the real no-GPU probe, so the encoder changes to libx264 and
        # the unchanged segment must be re-rendered, not reused.
        out=self._out()
        with patch("montage_studio.media.probe_nvenc",return_value=(True,"")), \
             patch("montage_studio.media.call",nvenc_success_call(media.call)):
            result=produce(self._project("auto"),out,self.ff,self.fp,instruction="疾走感")
        manifest=Path(result["manifest"])
        self.assertEqual(_json_read(manifest)["segments"][0]["encoder"],"h264_nvenc")
        new=revise(manifest,self._out(),None,None,self.ff,self.fp,
                   instruction=self._revision_instruction(manifest),preset="clean")
        self.assertEqual(new["qa"]["reused_segments"],0)
        newer=_json_read(new["manifest"])
        self.assertTrue(all(r["encoder"]=="libx264" for r in newer["segments"]))
        self.assertTrue(all(not r["reused"] for r in newer["segments"]))

    def test_old_manifest_without_encoder_keys_loads_and_rerenders(self):
        # Downgrade a new manifest to the pre-NVENC shape (no encoder
        # keys in the engine or rows, cache keys computed with the
        # stripped engine) and prove revise() still loads it and
        # re-renders every segment instead of failing.
        out=self._out()
        result=produce(self._project("auto"),out,self.ff,self.fp,instruction="疾走感")
        manifest=Path(result["manifest"])
        self._downgrade(manifest)
        new=revise(manifest,self._out(),None,None,self.ff,self.fp,
                   instruction=self._revision_instruction(manifest),preset="clean")
        self.assertEqual(new["qa"]["reused_segments"],0)
        newer=_json_read(new["manifest"])
        self.assertTrue(all(r["encoder"]=="libx264" for r in newer["segments"]))

    def _downgrade(self,manifest_path):
        p=Path(manifest_path)
        m=_json_read(p)
        engine={k:v for k,v in m["engine"].items() if k not in ("encoder","encoder_policy")}
        m["engine"]=engine
        m["project"].pop("encoder_policy",None)
        for i,row in enumerate(m["segments"]):
            row.pop("encoder",None)
            row.pop("encoder_fallback",None)
            shot=m["plan"]["shots"][i]
            style=validate_style(m["styles"][row["shot_id"]])
            capture=m["captures"].get(row["shot_id"])
            row["cache_key"]=_key(shot,style,capture,m["assets"],engine)
        p.write_text(json.dumps(m,ensure_ascii=False,allow_nan=False,indent=2)+"\n",encoding="utf-8")
        complete_path=p.parent/"complete.json"
        complete=_json_read(complete_path)
        complete["manifest_sha256"]=_sha(p)
        complete_path.write_text(json.dumps(complete,ensure_ascii=False,allow_nan=False,indent=2)+"\n",
                                 encoding="utf-8")


class GuiEncoderPolicyTests(unittest.TestCase):
    def _values(self):
        return {"recording":"r.mp4","music":"m.wav","events_json":"e.json",
                "aliases":"Owner","music_start":"0",
                "match0":"0","video0":"0","match1":"8","video1":"8"}

    def test_default_is_auto(self):
        self.assertEqual(project_from_fields(self._values())["encoder_policy"],"auto")

    def test_explicit_policies(self):
        for policy in ("auto","nvenc","cpu"):
            v=self._values();v["encoder_policy"]=policy
            self.assertEqual(project_from_fields(v)["encoder_policy"],policy)

    def test_unknown_policy_raises(self):
        v=self._values();v["encoder_policy"]="bogus"
        with self.assertRaises(ValueError):
            project_from_fields(v)


if __name__=="__main__":
    unittest.main()
