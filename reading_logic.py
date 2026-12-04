"""Smart WARI: ตรรกะตรวจค่ามิเตอร์ (ไม่พึ่ง DB / YOLO / FastAPI เพื่อให้ทดสอบแยกได้)

หลักการ
  1. โหวตทีละหลักจากหลายเฟรม (ถ่าย 3 ภาพต่อรอบ) ถ่วงน้ำหนักด้วยความมั่นใจของ YOLO
  2. ห้าม "ซ่อมหลักเลข" ให้ตรงกับค่าก่อนหน้า ถ้าไม่ผ่านเกณฑ์ -> ส่งเข้าคิวตรวจทาน เก็บรูปไว้ให้คนยืนยัน
  3. ตรวจความสมเหตุสมผลด้วยเวลา: เพิ่มได้ไม่เกิน (ชั่วโมงที่ผ่านไป x อัตราไหลสูงสุด) และห้ามลดลง
  4. น้ำพุ่งสูง (เช่น ท่อรั่ว/ก๊อกเปิดทิ้ง) ต้อง "วัดได้" ไม่ใช่ถูกทิ้งเป็นค่าผิด:
     ถ้าเพิ่มเกินเกณฑ์ปกติ แต่ภาพอ่านมั่นใจสูง (ทุกหลักเลขเต็ม >= HIGH_CONF, เฟรมเห็นตรงกัน)
     และยังไม่เกินเพดาน HARD_FLOW_M3H -> บันทึกพร้อมแฟลก "spike" แจ้งเตือนผู้ดูแล
     ถ้าเกินเพดาน หรืออ่านไม่มั่นใจ -> ยังส่งเข้าคิวตรวจทานเหมือนเดิม (กันอ่านหลักหน้าผิด เช่น 4017 -> 9017)
"""
import os
from collections import defaultdict
from dataclasses import dataclass, field
from typing import List, Optional

N_DIGITS = int(os.getenv("METER_DIGITS", "7"))          # 4 หลัก m³ + 3 หลักล้อแดง
INT_DIGITS = int(os.getenv("METER_INT_DIGITS", "4"))
ROLLING_DIGITS = int(os.getenv("METER_ROLLING_DIGITS", "2"))   # หลักท้ายที่ล้อหมุนค้างครึ่งหลักได้

MAX_FLOW_M3H = float(os.getenv("MAX_FLOW_M3H", "4"))          # อัตราไหลสูงสุดของบ้านหนึ่งหลัง (m³/ชม.)
HARD_FLOW_M3H = float(os.getenv("HARD_FLOW_M3H", "30"))       # เพดานอัตราไหลที่ยังเชื่อว่าเป็นของจริง (ท่อแตกใหญ่ ๆ)
JUMP_SLACK_M3 = float(os.getenv("JUMP_SLACK_M3", "0.05"))     # เผื่อคลาดเคลื่อนเล็กน้อย
BACKWARD_TOL_M3 = float(os.getenv("BACKWARD_TOL_M3", "0.010"))  # ลดลงไม่เกินนี้ = หลักท้ายคลาด ใช้ค่าเดิม
FIRST_READING_TOL_M3 = float(os.getenv("FIRST_READING_TOL_M3", "0.100"))  # ภาพแรกต้องใกล้ค่าที่ช่างกรอก

# ใช้ทศนิยมกี่ตำแหน่ง (นับจากหลักล้อแดงตัวแรก) หลักที่เหลือ "ไม่สนใจ" ทั้งค่าและความมั่นใจ
#   1 (ค่าเริ่มต้น) = 4 หลักเต็ม + ทศนิยม 1 ตำแหน่ง   0 = เฉพาะเลขเต็ม   3 = ใช้ครบ 7 หลักแบบเดิม
KEEP_DECIMALS = max(0, min(int(os.getenv("METER_KEEP_DECIMALS", "1")), N_DIGITS - INT_DIGITS))

MIN_CONF_STABLE = float(os.getenv("MIN_CONF_STABLE", "0.50"))    # หลักหน้า (ไม่ใช่ล้อหมุน)
MIN_CONF_ROLLING = float(os.getenv("MIN_CONF_ROLLING", "0.30"))  # หลักท้าย
HIGH_CONF = float(os.getenv("HIGH_CONF", "0.75"))

# ---- decide(): ตัดสินอัตโนมัติ ไม่พึ่งคนตรวจ ----
SCORE_EPS = float(os.getenv("SCORE_EPS", "0.02"))            # กันล็อก 0 เมื่อตัวเลือกไม่มีคะแนนจากภาพ
MIN_SUPPORT = float(os.getenv("MIN_SUPPORT", "0.05"))        # หลักหน้าที่เลือกต้องมีภาพสนับสนุนอย่างน้อยเท่านี้
FIRST_WINDOW_M3 = float(os.getenv("FIRST_WINDOW_M3", "3.0")) # ภาพแรกยอมให้สูงกว่าค่าเริ่มต้นที่ช่างกรอกได้ไม่เกินนี้
MAX_CANDIDATES = int(os.getenv("MAX_CANDIDATES", "200000"))
# prior: บ้านส่วนใหญ่ใช้น้ำช้ากว่าเพดาน MAX_FLOW_M3H มาก -> ในช่วงที่เป็นไปได้ ให้ค่าที่เพิ่มน้อยกว่าได้เปรียบเล็กน้อย
# (ภาพที่ชัดยังชนะได้) ปิดด้วย TYPICAL_FLOW_M3H=0
TYPICAL_FLOW_M3H = float(os.getenv("TYPICAL_FLOW_M3H", "0.3"))
FIRST_TYPICAL_M3 = float(os.getenv("FIRST_TYPICAL_M3", "0.5"))


def digits_to_value(text: str, n: int = N_DIGITS, int_digits: int = INT_DIGITS) -> float:
    return int(text) / (10 ** (n - int_digits))


def vote_digits(frames: List[List[dict]], n: int = N_DIGITS, scores: Optional[list] = None,
                weights: Optional[List[float]] = None) -> dict:
    """frames: แต่ละเฟรมคือลิสต์ [{"digit": "4", "conf": 0.83}, ...] เรียงซ้าย->ขวา
    ใช้เฉพาะเฟรมที่เจอตัวเลขครบ n หลัก แล้วโหวตทีละหลักถ่วงน้ำหนักด้วย conf

    scores (ไม่บังคับ): ลิสต์ขนานกับ frames ของ [{digit: conf, ...} x n] = ตัวเลือกรองทุกอันที่โมเดลเห็นในแต่ละหลัก
    weights (ไม่บังคับ): น้ำหนักต่อเฟรม (เช่น เฟรมที่คมกว่าได้มากกว่า) ใช้เมื่อมี scores
    ผลลัพธ์มีคีย์ "scores" เสมอ = [{digit: คะแนนเฉลี่ยข้ามเฟรม}] ต่อหลัก ใช้ตัดสินใจใน decide()"""
    total = len(frames)
    idx = [k for k, f in enumerate(frames) if f and len(f) == n]
    valid = [frames[k] for k in idx]
    if not valid:
        best_len = max((len(f) for f in frames if f), default=0)
        return {"ok": False, "reason": f"เจอตัวเลข {best_len} หลัก (ต้องการ {n} หลัก)",
                "valid_frames": 0, "total_frames": total, "digits": [], "confs": [],
                "agree": [], "contested": [], "split": [], "scores": []}
    use_scores = scores is not None and all(scores[k] and len(scores[k]) == n for k in idx)
    w = [float(weights[k]) if weights else 1.0 for k in idx]
    wsum = sum(w) or 1.0
    digits, confs, agree, contested, split, agg_scores = [], [], [], [], [], []
    for i in range(n):
        score, cnt = defaultdict(float), defaultdict(int)
        for f in valid:
            d = str(f[i]["digit"])
            score[d] += float(f[i]["conf"])
            cnt[d] += 1
        if use_scores:
            mean = defaultdict(float)
            for k, wk in zip(idx, w):
                for d, c in scores[k][i].items():
                    mean[str(d)] += wk * float(c) / wsum
            agg = dict(mean)
            if agg:
                win = max(agg, key=lambda d: (agg[d], cnt.get(d, 0)))
                digits.append(win)
                confs.append(agg[win])
                agree.append(cnt.get(win, 0))
                agg_scores.append(agg)
                if len(valid) > 1 and cnt.get(win, 0) < len(valid):
                    split.append(i)
                    if cnt.get(win, 0) * 2 <= len(valid):
                        contested.append(i)
                continue
        win = max(score, key=lambda k: (score[k], cnt[k]))
        digits.append(win)
        confs.append(score[win] / cnt[win])
        agree.append(cnt[win])
        agg_scores.append({d: score[d] / len(valid) for d in score})
        if len(valid) > 1 and cnt[win] < len(valid):
            split.append(i)                       # ไม่เป็นเอกฉันท์
            if cnt[win] * 2 <= len(valid):        # ไม่มีเสียงข้างมากชัดเจน
                contested.append(i)
    return {"ok": True, "text": "".join(digits), "digits": digits, "confs": confs, "agree": agree,
            "contested": contested, "split": split, "scores": agg_scores,
            "valid_frames": len(valid), "total_frames": total}


@dataclass
class Verdict:
    accept: bool
    value: Optional[float]            # ค่าที่จะบันทึก (เมื่อ accept)
    candidate: Optional[float]        # ค่าที่อ่านได้ (ใช้แสดงในคิวตรวจทาน)
    note: str
    flags: List[str] = field(default_factory=list)
    text: Optional[str] = None        # เลขหลักที่ใช้จริง (ก่อนเติมศูนย์) เมื่อ accept ผ่าน decide()
    confs: Optional[List[float]] = None   # ความสนับสนุนจากภาพของแต่ละหลักที่เลือก


def _pos(idx):
    return ", ".join(str(i + 1) for i in idx)


SNAP_ENABLED = os.getenv("SNAP_TO_REFERENCE", "1") != "0"


def _ref_text(ref: float, used: int, keep: int) -> str:
    return f"{int(ref * 10 ** keep + 1e-6):0{used}d}"


def evaluate(vote: Optional[dict], prev_value: Optional[float] = None,
             hours_since_prev: Optional[float] = None, initial_value: Optional[float] = None,
             n: int = N_DIGITS, int_digits: int = INT_DIGITS) -> Verdict:
    if not vote or not vote.get("ok"):
        return Verdict(False, None, None, (vote or {}).get("reason") or "อ่านเลขไม่ได้", ["no_read"])

    digits, confs = vote["digits"], vote["confs"]
    keep = KEEP_DECIMALS if n == N_DIGITS and int_digits == INT_DIGITS else n - int_digits
    legacy = keep >= n - int_digits
    used = int_digits + keep
    # หลักที่ไม่ใช้ (หลังทศนิยมที่เลือก) ตัดเป็น 0 ไม่นับเป็นค่าและไม่นำมาตรวจ
    cand = round(digits_to_value("".join(digits[:used]) + "0" * (n - used), n, int_digits), 3)
    if legacy:
        head = list(range(0, n - ROLLING_DIGITS))
        tail = list(range(n - ROLLING_DIGITS, n))
    else:
        head = list(range(0, int_digits))          # เลขเต็ม (ล้อดำ)
        tail = list(range(int_digits, used))       # ทศนิยมที่เก็บไว้ (ล้อแดงตัวแรก ฯลฯ)
    res = 0.0 if legacy else 10.0 ** (-keep)       # ความละเอียดของค่าที่เก็บ (ตัดทิ้งไม่ปัดเศษ)
    reasons, flags, notes = [], [], []

    # ---- แก้หลักที่อ่านผิดตัวเดียวโดยอิงค่าอ้างอิง (ค่าก่อนหน้า หรือค่าเริ่มต้นที่ช่างกรอก) ----
    # ใช้เมื่อ "เป็นไปไม่ได้ทางกายภาพ" เท่านั้น: ค่าลดลง (มิเตอร์ไม่ถอยหลัง) หรือภาพแรกไม่ตรงค่าเริ่มต้น
    # และต่างจากค่าอ้างอิงเพียงหลักเดียว (เช่น 4015.1 ที่จริงคือ 4017.1) ถ้าต่างตั้งแต่ 2 หลักขึ้นไปไม่แก้ ส่งเข้าคิวตรวจ
    snapped = None
    ref = prev_value if prev_value is not None else initial_value
    if SNAP_ENABLED and ref is not None and not legacy and 0 <= ref < 10 ** int_digits:
        impossible = (cand < prev_value - max(BACKWARD_TOL_M3, res)) if prev_value is not None \
            else abs(cand - ref) > FIRST_READING_TOL_M3 + res
        rt, ct = _ref_text(ref, used, keep), "".join(digits[:used])
        diff = [i for i in range(used) if rt[i] != ct[i]]
        head_diff = [i for i in diff if i < int_digits]
        tail_diff = [i for i in diff if i >= int_digits]
        # เลขเต็มผิดตัวเดียว + ทศนิยมต่างไปด้วย (เช่น จริง 4017.4 อ่านเป็น 4012.4 โดยค่าก่อนหน้า 4017.3)
        # ใช้เลขเต็มของค่าอ้างอิง แล้วคงทศนิยมที่อ่านได้ไว้ ต้องได้ค่าที่เป็นไปได้ (ไม่ลดลง/ใกล้ค่าเริ่มต้น) จึงจะแก้
        if impossible and len(head_diff) == 1 and tail_diff:
            i = head_diff[0]
            alt = list(ct)
            alt[i] = rt[i]
            alt_val = int("".join(alt)) / 10 ** keep
            ok_alt = (alt_val >= prev_value) if prev_value is not None \
                else abs(alt_val - ref) <= FIRST_READING_TOL_M3 + res
            if ok_alt:
                snapped = i
                digits = list(digits)
                confs = list(confs)
                old_d = digits[i]
                digits[i], confs[i] = rt[i], 1.0
                cand = round(digits_to_value("".join(digits[:used]) + "0" * (n - used), n, int_digits), 3)
                vote = dict(vote)
                vote["contested"] = [x for x in vote.get("contested", []) if x != i]
                vote["split"] = [x for x in vote.get("split", []) if x != i]
                flags.append("snapped")
                notes.append(f"เลขหลักที่ {i + 1} AI อ่านเป็น {old_d} แก้เป็น {rt[i]} ตามเลขเต็มของค่า"
                             f"{'ก่อนหน้า' if prev_value is not None else 'เริ่มต้นที่ช่างกรอก'} {ref:.{keep}f} (ทศนิยมใช้ที่อ่านได้)")
        elif impossible and len(diff) == 1:
            snapped = diff[0]
            digits = list(digits)
            confs = list(confs)
            old_d = digits[snapped]
            digits[snapped], confs[snapped] = rt[snapped], 1.0
            cand = round(digits_to_value("".join(digits[:used]) + "0" * (n - used), n, int_digits), 3)
            vote = dict(vote)
            vote["contested"] = [i for i in vote.get("contested", []) if i != snapped]
            vote["split"] = [i for i in vote.get("split", []) if i != snapped]
            flags.append("snapped")
            notes.append(f"หลักที่ {snapped + 1} AI อ่านเป็น {old_d} แก้เป็น {rt[snapped]} ตามค่า"
                         f"{'ก่อนหน้า' if prev_value is not None else 'เริ่มต้นที่ช่างกรอก'} {ref:.{keep}f}")

    low_head = [i for i in head if confs[i] < MIN_CONF_STABLE]
    if low_head:
        reasons.append(f"ความมั่นใจต่ำที่หลักที่ {_pos(low_head)} (ต่ำกว่า {MIN_CONF_STABLE:.0%})")
        flags.append("low_conf_head")
    cont_head = [i for i in vote.get("contested", []) if i in head]
    if cont_head:
        reasons.append(f"เฟรมอ่านไม่ตรงกันที่หลักที่ {_pos(cont_head)}")
        flags.append("contested_head")
    low_tail = [i for i in tail if confs[i] < MIN_CONF_ROLLING]
    if low_tail:
        reasons.append(f"ความมั่นใจต่ำที่หลักท้ายที่ {_pos(low_tail)}")
        flags.append("low_conf_tail")

    if [i for i in vote.get("split", []) if i in tail]:
        notes.append("หลักท้ายแกว่ง (ล้อหมุน)")
    if not legacy:
        notes.append(f"เก็บทศนิยม {keep} ตำแหน่ง (หลักท้ายที่เหลือไม่ใช้)")
    if vote.get("total_frames", 1) > 1 and vote.get("valid_frames", 1) < vote.get("total_frames", 1):
        notes.append(f"ใช้ได้ {vote['valid_frames']}/{vote['total_frames']} เฟรม")

    value = cand
    if prev_value is None:
        if initial_value is not None:
            first_tol = FIRST_READING_TOL_M3 + res
            if abs(cand - initial_value) > first_tol:
                reasons.append(f"ภาพแรกอ่านได้ {cand:.3f} ต่างจากค่าเริ่มต้นที่ช่างกรอก {initial_value:.3f} "
                               f"เกิน {first_tol:g} m³")
                flags.append("first_vs_initial")
        else:
            notes.append("ภาพแรก ไม่มีค่าอ้างอิง")
    else:
        delta = round(cand - prev_value, 3)
        hours = max(hours_since_prev or 0.0, 0.0)
        allowed = hours * MAX_FLOW_M3H + JUMP_SLACK_M3 + res
        back_tol = BACKWARD_TOL_M3 if (legacy or keep == 0) else max(BACKWARD_TOL_M3, res)
        if delta < -back_tol:
            reasons.append(f"ค่าลดลงจาก {prev_value:.3f} เป็น {cand:.3f}")
            flags.append("backward")
        elif delta < 0:
            value = prev_value
            notes.append(f"ค่าคลาดเคลื่อนเล็กน้อย {delta:+.3f} ใช้ค่าก่อนหน้า")
            flags.append("clamped")
        elif delta > allowed:
            hard = hours * HARD_FLOW_M3H + JUMP_SLACK_M3 + res
            head_min = min((confs[i] for i in head), default=0.0)
            solid = (not reasons and head_min >= HIGH_CONF
                     and not [i for i in vote.get("split", []) if i in head])
            if solid and delta <= hard:
                rate = delta / hours if hours > 0.01 else delta
                flags.append("spike")
                notes.append(f"ใช้น้ำพุ่งสูง +{delta:.1f} m³ ใน {hours:.1f} ชม. (≈{rate:.1f} m³/ชม.) ควรตรวจท่อรั่ว/ก๊อกเปิดทิ้ง")
            else:
                reasons.append(f"เพิ่มขึ้น {delta:.3f} m³ ใน {hours:.2f} ชม. "
                               f"เกินเกณฑ์ {allowed:.3f} m³ (อัตราไหลสูงสุด {MAX_FLOW_M3H:g} m³/ชม.)")
                flags.append("too_fast")

    if reasons:
        return Verdict(False, None, cand, "; ".join(reasons), flags)
    return Verdict(True, value, cand, "; ".join(notes) if notes else "ปกติ", flags)

# ======================================================================================
# decide(): ตัดสินค่าอัตโนมัติ (ไม่มีคิวให้คนตรวจ)
#
# แนวคิด: ล้อมิเตอร์เป็นเครื่องวัดแบบสะสม -> ค่าใหม่ต้อง "ไม่ลดลง" และ "ไม่เพิ่มเกิน เวลา x อัตราไหลสูงสุด"
#   1) มีค่าก่อนหน้า (หรือค่าเริ่มต้นที่ช่างกรอก) = จุดตั้งต้น -> ไล่ทุกค่าที่เป็นไปได้ในช่วงนั้น
#      แล้วเลือกค่าที่ภาพ "สนับสนุนมากที่สุด" (ผลรวม log ของคะแนนตัวเลือกทุกหลัก รวมตัวเลือกรองที่โมเดลเห็น)
#      เช่นภาพที่โมเดลเห็น 2 (0.75) กับ 7 (0.40) ในหลักหน่วย ถ้า 2 ทำให้ค่าถอยหลัง จะเลือก 7 เอง
#   2) น้ำพุ่งจริง: ค่าที่เกินช่วงปกติแต่ภาพมั่นใจสูงทุกหลัก/เฟรมตรงกัน/ไม่เกินเพดาน -> บันทึกพร้อมแฟลก spike
#   3) ไม่มีตัวเลือกใดในช่วงที่ภาพรองรับ -> "hold" ไม่บันทึกและไม่ต้องมีใครมาแก้ ครั้งถัดไปลองใหม่
#   4) ไม่มีจุดตั้งต้นที่เชื่อได้ (เช่น ค่าเริ่มต้นช่างกรอกผิด) -> รับค่าอ่านตรง ๆ ถ้ามั่นใจ พร้อมแฟลก unanchored
# ข้อจำกัด: ถ้าจุดตั้งต้นผิด ค่าถัดไปจะอิงจุดผิดนั้น จึงต้องให้ช่างกรอกค่าเริ่มต้นที่ถูกต้อง
# ======================================================================================
def decide(vote: Optional[dict], prev_value: Optional[float] = None,
           hours_since_prev: Optional[float] = None, initial_value: Optional[float] = None,
           n: int = N_DIGITS, int_digits: int = INT_DIGITS) -> Verdict:
    import math

    if not vote or not vote.get("ok"):
        return Verdict(False, None, None, (vote or {}).get("reason") or "อ่านเลขไม่ได้", ["no_read"])
    keep = KEEP_DECIMALS if n == N_DIGITS and int_digits == INT_DIGITS else n - int_digits
    if keep >= n - int_digits or not vote.get("scores"):
        return evaluate(vote, prev_value, hours_since_prev, initial_value, n, int_digits)   # โหมดเดิม 7 หลักเต็ม

    used = int_digits + keep
    f = 10 ** keep
    res = 1.0 / f
    scores = vote["scores"][:used]
    u_text = "".join(vote["digits"][:used])
    u_confs = [float(c) for c in vote["confs"][:used]]
    u_unit = int(u_text)
    u_val = round(u_unit / f, 3)
    head = range(int_digits)
    split_head = [i for i in vote.get("split", []) if i in head]
    cont_head = [i for i in vote.get("contested", []) if i in head]
    head_min = min(u_confs[i] for i in head)
    solid = head_min >= HIGH_CONF and not split_head
    log_tab = [[math.log(float(s.get(str(d), 0.0)) + SCORE_EPS) for d in range(10)] for s in scores]

    def support(text):
        return [float(scores[i].get(ch, 0.0)) for i, ch in enumerate(text)]

    def best_in(unit_lo, unit_hi, typical_m3):
        unit_lo = max(0, unit_lo)
        unit_hi = min(10 ** used - 1, unit_hi, unit_lo + MAX_CANDIDATES - 1)
        best = None
        for u in range(unit_lo, unit_hi + 1):
            t = f"{u:0{used}d}"
            ll = sum(log_tab[i][ord(ch) - 48] for i, ch in enumerate(t))
            if typical_m3 > 0:
                ll -= (u - unit_lo) / f / typical_m3
            if best is None or ll > best[0]:
                best = (ll, t)
        return best[1] if best else None

    def weak_head(text):
        sup = support(text)
        return [i for i in head if sup[i] < MIN_SUPPORT]

    def plausible(text):
        """ตัวเลือกจากช่วงที่เป็นไปได้ ใช้ได้เมื่อภาพรองรับทุกหลักหน้า หรือต่างจากที่ภาพอ่านได้เพียงหลักเดียว
        (ผิดหลักเดียวคือรูปแบบที่พบจริง เช่น 7 อ่านเป็น 2 โดยหลักอื่นตรงหมด) ต่างตั้งแต่ 2 หลักขึ้นไปต้องมีภาพรองรับ"""
        if text is None:
            return False
        if not weak_head(text):
            return True
        return sum(a != b for a, b in zip(text, u_text)) <= 1

    def accept(text, flags, notes):
        val = round(int(text) / f, 3)
        if prev_value is not None and val < prev_value:
            val = prev_value
            flags = flags + ["clamped"]
        return Verdict(True, val, val, "; ".join(notes) if notes else "ปกติ", flags, text, support(text))

    def hold(reason, flags):
        return Verdict(False, None, u_val, reason, ["hold"] + flags)

    def unanchored(extra_flags, extra_notes):
        low = [i for i in head if u_confs[i] < MIN_CONF_STABLE]
        if low or cont_head:
            why = []
            if low:
                why.append(f"ความมั่นใจต่ำที่หลักที่ {_pos(low)}")
            if cont_head:
                why.append(f"เฟรมอ่านไม่ตรงกันที่หลักที่ {_pos(cont_head)}")
            return hold("ยังไม่มีค่าอ้างอิงที่เชื่อได้และ" + "; ".join(why) + " (รอรอบถัดไป)", extra_flags)
        return accept(u_text, ["unanchored"] + extra_flags,
                      extra_notes + ["ไม่มีค่าอ้างอิงที่เชื่อได้ ใช้ค่าที่อ่านได้โดยตรง"])

    notes = []
    if [i for i in vote.get("split", []) if i not in head]:
        notes.append("หลักท้ายแกว่ง (ล้อหมุน)")
    if vote.get("total_frames", 1) > 1 and vote.get("valid_frames", 1) < vote.get("total_frames", 1):
        notes.append(f"ใช้ได้ {vote['valid_frames']}/{vote['total_frames']} เฟรม")

    # ---------- มีค่าก่อนหน้า ----------
    if prev_value is not None:
        hours = max(hours_since_prev or 0.0, 0.0)
        allowed = hours * MAX_FLOW_M3H + JUMP_SLACK_M3 + res
        unit_lo = int(math.floor(prev_value * f + 1e-6))
        unit_hi = int(math.floor((prev_value + allowed) * f + 1e-6))
        if unit_lo <= u_unit <= unit_hi:
            return accept(u_text, [], notes)
        delta = round(u_val - prev_value, 3)
        if u_unit > unit_hi:
            hard = hours * HARD_FLOW_M3H + JUMP_SLACK_M3 + res
            if solid and delta <= hard:
                rate = delta / hours if hours > 0.01 else delta
                return accept(u_text, ["spike"], notes + [
                    f"ใช้น้ำพุ่งสูง +{delta:.1f} m³ ใน {hours:.1f} ชม. (≈{rate:.1f} m³/ชม.) ควรตรวจท่อรั่ว/ก๊อกเปิดทิ้ง"])
        typical = (hours * TYPICAL_FLOW_M3H + res) if TYPICAL_FLOW_M3H > 0 else 0.0
        c_text = best_in(unit_lo, unit_hi, typical)
        if plausible(c_text):
            if c_text != u_text:
                why = "ค่าลดลง" if u_unit < unit_lo else "เพิ่มเร็วเกินไป"
                notes.append(f"ภาพอ่านเป็น {u_val:.{keep}f} ({why}จาก {prev_value:.{keep}f}) "
                             f"เลือกค่า {int(c_text) / f:.{keep}f} ที่ภาพรองรับมากที่สุดในช่วงที่เป็นไปได้")
            fl = ["constrained"] + (["too_fast"] if u_unit > unit_hi else ["backward"] if u_unit < unit_lo else [])
            return accept(c_text, fl, notes)
        reason = (f"ภาพอ่านได้ {u_val:.{keep}f} ไม่สอดคล้องกับค่าก่อนหน้า {prev_value:.{keep}f} "
                  f"และไม่มีตัวเลือกจากภาพที่อยู่ในช่วงที่เป็นไปได้ (รอรอบถัดไป)")
        return hold(reason, ["backward" if u_unit < unit_lo else "too_fast"])

    # ---------- ภาพแรก: ใช้ค่าเริ่มต้นของช่างเป็นจุดตั้งต้น ถ้าเชื่อได้ ----------
    if initial_value is not None and 0 <= initial_value < 10 ** int_digits:
        unit_lo = int(math.floor((initial_value - FIRST_READING_TOL_M3) * f + 1e-6))
        unit_hi = int(math.floor((initial_value + FIRST_WINDOW_M3) * f + 1e-6))
        if unit_lo <= u_unit <= unit_hi:
            return accept(u_text, [], notes + ["ภาพแรกตรงกับค่าเริ่มต้นที่ช่างกรอก"])
        c_text = best_in(unit_lo, unit_hi, FIRST_TYPICAL_M3 if TYPICAL_FLOW_M3H > 0 else 0.0)
        if plausible(c_text):
            notes.append(f"ภาพอ่านได้ {u_val:.{keep}f} ต่างจากค่าเริ่มต้นที่ช่างกรอก {initial_value:.{keep}f} "
                         f"เลือกค่า {int(c_text) / f:.{keep}f} ที่ภาพรองรับมากที่สุดใกล้ค่าเริ่มต้น")
            return accept(c_text, ["constrained", "anchored_first"], notes)
        # ค่าเริ่มต้นไม่ตรงกับภาพเลย (เช่นกรอกผิด) -> ไม่เชื่อ ใช้ค่าที่อ่านได้
        return unanchored(["initial_ignored"],
                          [f"ค่าเริ่มต้น {initial_value:.{keep}f} ไม่สอดคล้องกับภาพ จึงไม่ใช้เป็นจุดตั้งต้น"] + notes)

    # ---------- ภาพแรก ไม่มีค่าอ้างอิง ----------
    return unanchored([], notes)
