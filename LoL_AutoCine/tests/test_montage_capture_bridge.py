"""Pure contract tests against real existing CameraPlan/Template/Scanner types."""
import copy
import json
import unittest

from core.camera import CameraPlan, RigInfo
from core.effects import Template
from core.players import Player
from core.scanner import Kill, ScanResult
from montage_studio.capture_bridge import draft_handoff, bind_capture_arguments
from montage_studio.planner import Sync, PlanError
from montage_studio.project import revise_plan
from test_montage_studio_preview import EVENTS, SYNC, plan


class CaptureBridgeTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan()
        self.events = copy.deepcopy(EVENTS)
        self.scan = ScanResult(3, [], 9., True, copy.deepcopy(EVENTS))
        self.player = Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER", selection_name="Ahri")
        self.approved = {"BLUE": ["third"]}

    def bind(self, shot=None, **overrides):
        opts = dict(sync=SYNC, source_events=self.events, scan=self.scan, player=self.player,
                    aliases=["Owner"], approved=self.approved, same_replay_confirmed=True)
        opts.update(overrides)
        return bind_capture_arguments(shot or self.plan["shots"][0], **opts)

    def test_draft_has_no_execution_authority(self):
        h = draft_handoff(self.plan, SYNC, True)
        self.assertFalse(h["recorded"])
        self.assertEqual(h["status"], "PLAN_ONLY_NOT_AUTHORIZED")
        self.assertEqual(h["live_replay_identity"], "NOT_VERIFIED")
        self.assertEqual(len(h["shots"]), 2)
        self.assertTrue(all(r["status"]=="WAIT_LIVE_EVIDENCE" for r in h["shots"]))
        self.assertEqual(json.loads(json.dumps(h)), h)
        self.assertEqual(draft_handoff(self.plan, SYNC, False)["shots"][0]["status"], "WAIT_REPLAY")

    def test_real_template_and_kill_abi(self):
        for shot in self.plan["shots"]:
            args = self.bind(shot)
            self.assertIsInstance(args.template, Template)
            self.assertTrue(all(isinstance(k, Kill) for k in args.kills))
            self.assertEqual([str(k.event_id) for k in args.kills], [e["id"] for e in shot["events"]])
            t = args.template
            self.assertEqual((t.style,t.camera_control_mode,t.fps,t.capture_fps),("third","fixed_auto",60,60))
            self.assertTrue(t.game_audio and t.smart_composition)
            self.assertAlmostEqual((args.end-args.start)*60,args.expected_frames)
            # Exactly how jobs._setup_clip feeds these legacy fields.
            p=CameraPlan(style=t.style,intensity=t.amp(),kill_time=args.kills[0].time,
                         kill_times=tuple(k.time for k in args.kills),scene_keyframes=tuple(t.scene_keyframes),
                         smart_composition=t.smart_composition,rig=RigInfo(mode="fps",third=True))
            p.camera_control_mode=t.camera_control_mode
            positions=[]
            for i in range(101):
                ts=args.start+(args.end-args.start)*i/100
                self.assertEqual(p.speed_at(ts),1.0)
                self.assertTrue(32<=p.fov_at(ts)<=100)
                y,z,f=p.keyframe_values(ts)
                self.assertTrue(abs(y)<=45 and abs(z)<=12 and abs(f)<=7)
                positions.append(p.offset_at(ts))
            self.assertNotEqual(positions[0],positions[50])
        self.assertEqual(self.plan,plan())  # no source mutation

    def test_no_replay_confirmation(self):
        with self.assertRaisesRegex(PlanError,"not confirmed"): self.bind(same_replay_confirmed=False)

    def test_not_complete_or_too_short(self):
        for scan in (ScanResult(3,[],9.,False,EVENTS),ScanResult(3,[],1.,True,EVENTS)):
            with self.subTest(scan=scan),self.assertRaises(PlanError): self.bind(scan=scan)

    def test_alias_mismatch(self):
        with self.assertRaisesRegex(PlanError,"aliases"): self.bind(aliases=["Another"])

    def test_side_approval_and_exclusion(self):
        for approved in ({},{"RED":["third"]},{"BLUE":["third_cinema"]}):
            with self.subTest(approved=approved),self.assertRaisesRegex(PlanError,"approval"):self.bind(approved=approved)
        for excluded in (["third"],["BLUE:third"]):
            with self.subTest(excluded=excluded),self.assertRaisesRegex(PlanError,"excluded"):self.bind(excluded=excluded)
        # RED-only exclusions must not suppress approved BLUE.
        self.bind(excluded=["RED:third"])

    def test_event_changes_hold(self):
        # Aligned criteria (2026-12-11 PC measurement): time diffs up to
        # 0.5s and ID-space differences between scans are accepted, so
        # the hold cases are a >0.5s shift and participant changes.
        for changes in ({"time":2.6},{"victim":"DifferentEnemy"},{"killer":"Enemy","victim":"Owner"}):
            self.scan.events[0]=dict(EVENTS[0],**changes)
            with self.subTest(changes=changes),self.assertRaises(PlanError):self.bind()
        self.scan.events=copy.deepcopy(EVENTS)+[dict(EVENTS[0])]
        with self.assertRaisesRegex(PlanError,"duplicate"):self.bind()

    def test_draft_rejects_drift_outside_anchors(self):
        for sync in (Sync(0,0,8,8.04),Sync(2,2,8,8)):
            h=draft_handoff(self.plan,sync,True)
            self.assertEqual(h["shots"][0]["status"],"HOLD_CAPTURE_PROPOSAL")

    def test_bad_keys_or_timing_not_eligible(self):
        for field,value in (("yaw",46),("time",float("nan")),("fov",8),("path","C:/else")):
            shot=copy.deepcopy(self.plan["shots"][0])
            shot["camera"]["scene_keyframes"][0][field]=value
            with self.subTest(field=field),self.assertRaises(PlanError):self.bind(shot)
        shot=copy.deepcopy(self.plan["shots"][0])
        shot["camera"]["capture_end_match_time"]+=.1
        with self.assertRaisesRegex(PlanError,"カメラ時刻とショット区間が合いません"):self.bind(shot)

    def test_revision_invalidates_derived_handoff(self):
        self.plan["capture_handoff"]=draft_handoff(self.plan,SYNC,True)
        r=revise_plan(self.plan,0,.5,grade=.4)
        self.assertEqual(r["capture_handoff"]["status"],"STALE_REBUILD_REQUIRED")
        self.assertFalse(r["capture_handoff"]["recorded"])
        self.assertEqual(self.plan["capture_handoff"]["status"],"PLAN_ONLY_NOT_AUTHORIZED")


if __name__=="__main__": unittest.main()
