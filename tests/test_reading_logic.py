import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("METER_KEEP_DECIMALS", "3")   # ชุดทดสอบเดิมตรวจแบบครบ 3 ทศนิยม (โหมดเดิม)
import reading_logic as rl


def frame(text, conf=0.9):
    return [{"digit": c, "conf": conf} for c in text]


class VoteTests(unittest.TestCase):
    def test_unanimous(self):
        v = rl.vote_digits([frame("4017088")] * 3)
        self.assertTrue(v["ok"])
        self.assertEqual(v["text"], "4017088")
        self.assertEqual(v["contested"], [])

    def test_majority_fixes_single_bad_frame(self):
        v = rl.vote_digits([frame("4017088"), frame("4012088"), frame("4017088")])
        self.assertEqual(v["text"], "4017088")
        self.assertEqual(v["contested"], [])
        self.assertEqual(v["split"], [3])

    def test_two_frames_disagree_is_contested(self):
        v = rl.vote_digits([frame("4017088"), frame("4012088")])
        self.assertIn(3, v["contested"])

    def test_wrong_digit_count_frames_ignored(self):
        v = rl.vote_digits([frame("401708"), frame("4017088"), frame("40170888")])
        self.assertTrue(v["ok"])
        self.assertEqual(v["valid_frames"], 1)

    def test_no_valid_frame(self):
        v = rl.vote_digits([frame("40170"), frame("401")])
        self.assertFalse(v["ok"])

    def test_confidence_weighting(self):
        a = frame("4017088", 0.4)
        b = frame("4012088", 0.9)
        c = frame("4017088", 0.4)
        v = rl.vote_digits([a, b, c])
        # น้ำหนักรวมของ '2' = 0.9 สูงกว่าของ '7' = 0.4+0.4 = 0.8 จึงชนะ
        self.assertEqual(v["digits"][3], "2")


class EvaluateTests(unittest.TestCase):
    def ok_vote(self, text, conf=0.9, frames=3):
        return rl.vote_digits([frame(text, conf)] * frames)

    def test_first_reading_without_reference(self):
        r = rl.evaluate(self.ok_vote("4017088"))
        self.assertTrue(r.accept)
        self.assertAlmostEqual(r.value, 4017.088)

    def test_first_reading_must_match_initial(self):
        r = rl.evaluate(self.ok_vote("4032039"), initial_value=4017.088)
        self.assertFalse(r.accept)
        self.assertIn("first_vs_initial", r.flags)
        r = rl.evaluate(self.ok_vote("4017090"), initial_value=4017.088)
        self.assertTrue(r.accept)

    def test_real_bad_sequence_from_screenshot(self):
        """ค่า raw_text จริงจากตาราง water_readings ของ meter_001 (มิเตอร์วางนิ่ง ~4017.09)"""
        prev, accepted = 4017.088, []
        for t in ["4032039", "4042035", "4012035", "4012098", "4017085", "4017085", "4017095"]:
            r = rl.evaluate(self.ok_vote(t, 0.7), prev_value=prev, hours_since_prev=1 / 60)
            if r.accept:
                accepted.append(t)
                prev = r.value
        # ต้องไม่รับค่าผิดที่กระโดด +15 หรือลดลงเลย และยอมรับเฉพาะค่าใกล้ 4017.09
        self.assertEqual(accepted, ["4017085", "4017085", "4017095"])
        self.assertAlmostEqual(prev, 4017.095)

    def test_too_fast_increase(self):
        r = rl.evaluate(self.ok_vote("4032039"), prev_value=4017.088, hours_since_prev=0.02)
        self.assertFalse(r.accept)
        self.assertIn("too_fast", r.flags)

    def test_real_spike_is_recorded_not_discarded(self):
        """น้ำพุ่ง +100 m³ ใน 12 ชม. (≈8 m³/ชม. เกินปกติ 4 แต่ไม่เกินเพดาน 30) ภาพมั่นใจสูง -> บันทึกพร้อมแฟลก spike"""
        r = rl.evaluate(self.ok_vote("4117088", 0.9), prev_value=4017.088, hours_since_prev=12)
        self.assertTrue(r.accept)
        self.assertIn("spike", r.flags)
        self.assertAlmostEqual(r.value, 4117.088)
        self.assertIn("พุ่ง", r.note)

    def test_spike_needs_confident_read(self):
        r = rl.evaluate(self.ok_vote("4117088", 0.7), prev_value=4017.088, hours_since_prev=12)
        self.assertFalse(r.accept)            # ความมั่นใจ 0.7 < 0.75 -> ไม่เชื่อว่าเป็นของจริง ส่งตรวจทาน
        self.assertIn("too_fast", r.flags)

    def test_spike_beyond_hard_limit_goes_to_review(self):
        r = rl.evaluate(self.ok_vote("4517088", 0.95), prev_value=4017.088, hours_since_prev=12)
        self.assertFalse(r.accept)            # +500 m³ ใน 12 ชม. เกินเพดาน 30 m³/ชม.
        self.assertIn("too_fast", r.flags)

    def test_spike_blocked_when_head_digit_flickers(self):
        digits = [[{"digit": c, "conf": 0.9} for c in t] for t in ("4117088", "4117088", "9117088")]
        r = rl.evaluate(rl.vote_digits(digits), prev_value=4017.088, hours_since_prev=12)
        self.assertFalse(r.accept)            # เฟรมหนึ่งเห็นหลักหน้าเป็น 9 -> ไม่ไว้ใจ

    def test_normal_usage_over_time(self):
        r = rl.evaluate(self.ok_vote("4017588"), prev_value=4017.088, hours_since_prev=12)
        self.assertTrue(r.accept)

    def test_small_backward_is_clamped(self):
        r = rl.evaluate(self.ok_vote("4017085"), prev_value=4017.088, hours_since_prev=1)
        self.assertTrue(r.accept)
        self.assertAlmostEqual(r.value, 4017.088)
        self.assertIn("clamped", r.flags)

    def test_big_backward_rejected(self):
        r = rl.evaluate(self.ok_vote("4012088"), prev_value=4017.088, hours_since_prev=1)
        self.assertFalse(r.accept)
        self.assertIn("backward", r.flags)

    def test_low_confidence_head_rejected(self):
        r = rl.evaluate(self.ok_vote("4017088", 0.4), prev_value=4017.088, hours_since_prev=1)
        self.assertFalse(r.accept)
        self.assertIn("low_conf_head", r.flags)

    def test_low_confidence_tail_only_is_ok(self):
        digits = [{"digit": c, "conf": 0.9 if i < 5 else 0.35} for i, c in enumerate("4017088")]
        r = rl.evaluate(rl.vote_digits([digits] * 3), prev_value=4017.080, hours_since_prev=1)
        self.assertTrue(r.accept)

    def test_not_enough_digits(self):
        r = rl.evaluate(rl.vote_digits([frame("40170")]), prev_value=4017.088)
        self.assertFalse(r.accept)
        self.assertIsNone(r.candidate)


class KeepOneDecimalTests(unittest.TestCase):
    """โหมดเก็บทศนิยม 1 ตำแหน่ง: หลักท้าย 2 หลักอ่านผิด/เบลอ ไม่กระทบผล"""

    def setUp(self):
        self._old = rl.KEEP_DECIMALS
        rl.KEEP_DECIMALS = 1

    def tearDown(self):
        rl.KEEP_DECIMALS = self._old

    def ev(self, text, confs=None, **kw):
        confs = confs or [0.9] * 7
        vote = {"ok": True, "text": text, "digits": list(text), "confs": confs, "agree": [3] * 7,
                "contested": [], "split": [], "valid_frames": 3, "total_frames": 3}
        return rl.evaluate(vote, **kw)

    def test_value_truncates_ignored_digits(self):
        v = self.ev("4017098", prev_value=4017.0, hours_since_prev=1)
        self.assertTrue(v.accept)
        self.assertAlmostEqual(v.value, 4017.0)

    def test_garbage_last_two_digits_same_value(self):
        a = self.ev("4017012", prev_value=4017.0, hours_since_prev=1)
        b = self.ev("4017099", prev_value=4017.0, hours_since_prev=1)
        self.assertEqual((a.accept, a.value), (b.accept, b.value))

    def test_low_conf_in_ignored_digits_not_blocking(self):
        v = self.ev("4017098", confs=[0.9, 0.9, 0.9, 0.9, 0.9, 0.05, 0.05], prev_value=4017.0, hours_since_prev=1)
        self.assertTrue(v.accept)

    def test_low_conf_in_integer_digits_still_blocks(self):
        v = self.ev("4017098", confs=[0.9, 0.9, 0.9, 0.2, 0.9, 0.9, 0.9], prev_value=4017.0, hours_since_prev=1)
        self.assertFalse(v.accept)

    def test_single_wrong_integer_digit_is_snapped_to_reference(self):
        v = self.ev("4012098", prev_value=4017.0, hours_since_prev=1)   # ผิดหลักเดียว -> evaluate() แก้ตามค่าก่อนหน้า
        self.assertTrue(v.accept)
        self.assertIn("snapped", v.flags)

    def test_two_wrong_integer_digits_still_rejected(self):
        v = self.ev("4912098", prev_value=4017.0, hours_since_prev=1)
        self.assertFalse(v.accept)
        self.assertTrue({"backward", "too_fast"} & set(v.flags))

    def test_one_step_flicker_of_decimal_digit_is_clamped(self):
        v = self.ev("4017298", prev_value=4017.3, hours_since_prev=1)   # ทศนิยมตัวแรกอ่าน 2 แทน 3
        self.assertTrue(v.accept)
        self.assertAlmostEqual(v.value, 4017.3)

    def test_first_reading_tolerance_accounts_for_truncation(self):
        v = self.ev("4017098", initial_value=4017.088)   # อ่านเป็น 4017.0 ต่างจาก 4017.088 = 0.088
        self.assertTrue(v.accept)
        v2 = self.ev("4028000", initial_value=4017.088)   # ต่างจากค่าเริ่มต้นตั้งแต่ 2 หลัก ไม่แก้ให้
        self.assertFalse(v2.accept)


def svote(text, alts=None, conf=0.9, frames=3, split_pos=None):
    """สร้างผลโหวตที่มีตัวเลือกรอง: alts = {ตำแหน่ง: {digit: conf}} (ตัวเลือกหลักคือ text ที่ conf)"""
    fr, sc = [], []
    for _ in range(frames):
        fr.append([{"digit": c, "conf": conf} for c in text])
        per = []
        for i, c in enumerate(text):
            d = {c: conf}
            d.update((alts or {}).get(i, {}))
            per.append(d)
        sc.append(per)
    return rl.vote_digits(fr, len(text), scores=sc)


class VoteScoresTests(unittest.TestCase):
    def test_scores_are_aggregated_and_kept(self):
        v = svote("4012100", alts={3: {"7": 0.4}})
        self.assertEqual(v["text"], "4012100")
        self.assertAlmostEqual(v["scores"][3]["7"], 0.4)
        self.assertAlmostEqual(v["scores"][3]["2"], 0.9)

    def test_scores_present_without_alt_input(self):
        v = rl.vote_digits([frame("4017088")] * 2)
        self.assertAlmostEqual(v["scores"][0]["4"], 0.9)

    def test_sharper_frame_weighs_more(self):
        a = [{"digit": c, "conf": 0.8} for c in "4017100"]
        b = [{"digit": c, "conf": 0.8} for c in "4012100"]
        sa = [{c: 0.8} for c in "4017100"]
        sb = [{c: 0.8} for c in "4012100"]
        v = rl.vote_digits([a, b], 7, scores=[sa, sb], weights=[1.0, 0.5])
        self.assertEqual(v["digits"][3], "7")


class DecideTests(unittest.TestCase):
    """decide(): ตัดสินอัตโนมัติ (โหมดเก็บทศนิยม 1 ตำแหน่ง) ไม่มีคิวให้คนตรวจ"""

    def setUp(self):
        self._old = rl.KEEP_DECIMALS
        rl.KEEP_DECIMALS = 1

    def tearDown(self):
        rl.KEEP_DECIMALS = self._old

    def test_normal_read_inside_window_is_accepted_unchanged(self):
        v = rl.decide(svote("4017300"), prev_value=4017.2, hours_since_prev=0.5)
        self.assertTrue(v.accept)
        self.assertAlmostEqual(v.value, 4017.3)
        self.assertEqual(v.flags, [])

    def test_alternative_candidate_fixes_confident_misread(self):
        # ภาพเห็นหลักที่ 4 เป็น 2 (0.75) แต่มี 7 (0.40) เป็นตัวเลือกรอง ค่าก่อนหน้า 4017.0 -> 2 ทำให้ค่าถอยหลัง เลือก 7
        v = rl.decide(svote("4012100", alts={3: {"2": 0.75, "7": 0.40}}, conf=0.9), prev_value=4017.0,
                      hours_since_prev=0.1)
        self.assertTrue(v.accept)
        self.assertAlmostEqual(v.value, 4017.1)
        self.assertIn("constrained", v.flags)

    def test_single_unsupported_digit_still_accepted(self):
        # ผิดหลักเดียวและตัวเลือกที่ถูกไม่มีคะแนนจากภาพเลย (ต่างจากที่อ่านได้หลักเดียว) -> รับพร้อมแฟลก
        v = rl.decide(svote("4012100"), prev_value=4017.0, hours_since_prev=0.1)
        self.assertTrue(v.accept)
        self.assertAlmostEqual(v.value, 4017.1)

    def test_two_unsupported_digits_are_held_not_guessed(self):
        v = rl.decide(svote("4912100"), prev_value=4017.0, hours_since_prev=0.1)
        self.assertFalse(v.accept)
        self.assertIn("hold", v.flags)
        self.assertIsNone(v.value)

    def test_never_goes_backwards(self):
        v = rl.decide(svote("4017000"), prev_value=4017.3, hours_since_prev=0.1)
        self.assertTrue(v.accept)
        self.assertGreaterEqual(v.value, 4017.3)

    def test_prior_prefers_small_increase_when_image_ambiguous(self):
        # หลักทศนิยมกำกวม 3 (0.5) vs 9 (0.5) ในเวลาสั้น ๆ ควรเลือกค่าที่เพิ่มน้อยกว่า
        v = rl.decide(svote("4017300", alts={4: {"9": 0.5}}, conf=0.5), prev_value=4017.2, hours_since_prev=0.2)
        self.assertTrue(v.accept)
        self.assertAlmostEqual(v.value, 4017.3)

    def test_real_spike_recorded_with_flag(self):
        v = rl.decide(svote("4117100"), prev_value=4017.0, hours_since_prev=12)
        self.assertTrue(v.accept)
        self.assertIn("spike", v.flags)
        self.assertAlmostEqual(v.value, 4117.1)

    def test_impossible_jump_is_not_recorded_as_spike(self):
        v = rl.decide(svote("4517100"), prev_value=4017.0, hours_since_prev=12)   # +500 m³ ใน 12 ชม. เกินเพดาน
        self.assertNotIn("spike", v.flags)
        if v.accept:
            self.assertLess(v.value, 4017.0 + 12 * rl.HARD_FLOW_M3H)

    def test_first_reading_uses_initial_as_anchor(self):
        v = rl.decide(svote("4012100", alts={3: {"7": 0.4}}), initial_value=4017.1)
        self.assertTrue(v.accept)
        self.assertAlmostEqual(v.value, 4017.1)
        self.assertIn("anchored_first", v.flags)

    def test_absurd_initial_is_ignored(self):
        v = rl.decide(svote("4018000"), initial_value=100.0)   # ช่างกรอกผิด (100 ทั้งที่มิเตอร์ ~4018)
        self.assertTrue(v.accept)
        self.assertAlmostEqual(v.value, 4018.0)
        self.assertIn("unanchored", v.flags)
        self.assertIn("initial_ignored", v.flags)

    def test_first_reading_without_reference_needs_confidence(self):
        self.assertTrue(rl.decide(svote("4018000", conf=0.9)).accept)
        v = rl.decide(svote("4018000", conf=0.3))
        self.assertFalse(v.accept)
        self.assertIn("hold", v.flags)

    def test_not_enough_digits(self):
        v = rl.decide(rl.vote_digits([frame("40170")]), prev_value=4017.0)
        self.assertFalse(v.accept)
        self.assertIn("no_read", v.flags)

    def test_support_values_returned_for_chosen_digits(self):
        v = rl.decide(svote("4017300"), prev_value=4017.2, hours_since_prev=0.5)
        self.assertEqual(v.text, "40173")
        self.assertEqual(len(v.confs), 5)

    def test_legacy_mode_falls_back_to_evaluate(self):
        rl.KEEP_DECIMALS = 3
        v = rl.decide(svote("4017088"), prev_value=4017.088, hours_since_prev=1)
        self.assertTrue(v.accept)


if __name__ == "__main__":
    unittest.main(verbosity=2)
