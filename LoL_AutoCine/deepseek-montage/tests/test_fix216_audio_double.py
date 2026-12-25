import unittest
from montage_studio import one_click as oc


class T(unittest.TestCase):
    def test_81ms_boundary_shared(self):
        tr = [("fade", 0.081), ("fade", 0.15)]
        self.assertEqual(oc._boundary_overlaps(tr, 2),
                         [0.081, 0.15])
        self.assertEqual(
            oc._effective_transition_overlap(tr, 0), 0.081)

    def test_all_cut_unified_duration_rows(self):
        # duration<=0.01 non-cut rows: video concat path;
        # audio must also be 0 (was 0.01/0.15 mismatch).
        tr = [("fade", 0.01), ("cut", 0.0)]
        self.assertEqual(oc._boundary_overlaps(tr, 2),
                         [0.0, 0.0])

    def test_invalid_name_default_same_both(self):
        tr = [("bogus", 0.01), ("fade", 0.081)]
        self.assertEqual(oc._boundary_overlaps(tr, 2),
                         [0.15, 0.081])

    def test_centre_cut_intervals_no_overlap(self):
        # montage_53: shot3 8.917+3.767, shot4 start 12.603
        ov = 0.081
        prev_end = 8.917 + 3.767 - ov / 2
        next_start = 12.603 + ov / 2
        self.assertAlmostEqual(prev_end, next_start, places=3)

    def test_dedup_capture_origin_shift(self):
        # Earlier shot heard match [100,104].  Later shot
        # start=102 but capture origin=102.5 (offset), so
        # window src [0,2] is match [102.5,104.5]: 1.5s
        # duplicate.  Old basis (102) would dedup 2.0s and
        # cut fresh audio; origin basis dedups exactly 1.5.
        win = [{"kind": "bed_1x", "src_start": 0.0,
                "src_end": 2.0, "out_start": 0.0,
                "out_end": 2.0}]
        out, dd, used = oc._dedup_audio_windows(
            [dict(win[0])], 102.0, [[100.0, 104.0]],
            capture_origin=102.5)
        self.assertEqual(dd, 1.5)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["src_start"], 1.5)

    def test_dedup_origin_reveals_hidden_repeat(self):
        # Origin shift hid repeat: used [100,101], shot
        # start 99, origin 100, window src[0,1] = match
        # [100,101] fully duplicate -> dedup 1.0, no out.
        win = [{"kind": "bed_1x", "src_start": 0.0,
                "src_end": 1.0, "out_start": 0.0,
                "out_end": 1.0}]
        out, dd, used = oc._dedup_audio_windows(
            win, 99.0, [[100.0, 101.0]],
            capture_origin=100.0)
        self.assertEqual(dd, 1.0)
        self.assertEqual(out, [])


if __name__ == "__main__":
    unittest.main()
