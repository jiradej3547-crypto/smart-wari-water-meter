"""วัดความแม่นยำของ YOLO + ระบบโหวต กับภาพจริงที่คุณรู้เลขที่ถูกต้อง

วิธีใช้
  1) รวบรวมภาพ raw จริง 30-100 ภาพ (ภาพที่ถ่ายรอบแล้วเก็บไว้ใน uploads/history/<มิเตอร์>/ ก็ใช้ได้)
     โดยเฉพาะภาพที่ระบบเคยอ่านผิด และภาพช่วงล้อเลขกำลังหมุน
  2) สร้าง labels.csv สองคอลัมน์: ชื่อไฟล์, เลข 7 หลักที่ถูกต้องตามที่เห็นด้วยตา (ไม่ต้องมีจุด)
        20261015_224312.jpg,4017088
        20261015_224505.jpg,4017090
  3) python eval_accuracy.py <โฟลเดอร์ภาพ> labels.csv [ชื่ออุปกรณ์ เช่น meter_001]

ผลที่ได้: อ่านถูกทั้ง 7 หลักกี่ %, ถูกกี่ % ต่อหลัก, และ "หลักหน้า 5 หลักถูกทั้งหมด" กี่ % (ตัวที่กระทบค่าน้ำจริง)
พร้อมตารางว่าความมั่นใจเท่าไรถึงเชื่อได้ เอาไว้ตั้ง MIN_CONF_STABLE
"""
import csv
import os
import sys
from collections import Counter

from reading_logic import N_DIGITS, ROLLING_DIGITS, INT_DIGITS, KEEP_DECIMALS

SHORT_LEN = INT_DIGITS + KEEP_DECIMALS   # ป้ายสั้นที่ระบบส่งออก (เช่น 40174) เทียบเฉพาะหลักที่ระบุ
from yolo_engine import extract_meter_reading


def main(folder, labels_csv, device="eval"):
    rows = []
    with open(labels_csv, encoding="utf-8-sig") as f:
        for r in csv.reader(f):
            if len(r) >= 2 and r[1].strip().isdigit() and len(r[1].strip()) in (N_DIGITS, SHORT_LEN):
                rows.append((r[0].strip(), r[1].strip()))
    if not rows:
        sys.exit(f"ไม่พบแถวที่ใช้ได้ใน {labels_csv} (ต้องเป็น ชื่อไฟล์,เลข {N_DIGITS} หรือ {SHORT_LEN} หลัก)")

    n = exact = head_ok = no_read = 0
    pos_ok = [0] * N_DIGITS
    pos_total = [0] * N_DIGITS
    conf_right, conf_wrong = [], []
    confusion = Counter()
    wrong_files = []

    for name, truth in rows:
        path = os.path.join(folder, name)
        if not os.path.exists(path):
            print("ข้าม (ไม่พบไฟล์):", name)
            continue
        res = extract_meter_reading([path], device)
        n += 1
        vote = res["vote"]
        if not vote.get("ok"):
            no_read += 1
            wrong_files.append((name, truth, res.get("final_text") or "-", "อ่านไม่ครบหลัก"))
            continue
        pred = vote["text"]
        L = len(truth)
        exact += pred[:L] == truth
        head_ok += pred[:min(L, N_DIGITS - ROLLING_DIGITS)] == truth[:min(L, N_DIGITS - ROLLING_DIGITS)]
        for i in range(L):
            pos_total[i] += 1
            ok = pred[i] == truth[i]
            pos_ok[i] += ok
            (conf_right if ok else conf_wrong).append(vote["confs"][i])
            if not ok:
                confusion[(truth[i], pred[i])] += 1
        if pred[:L] != truth:
            wrong_files.append((name, truth, pred[:L], ""))

    print(f"\nภาพที่ประเมิน: {n}   อ่านไม่ครบหลัก: {no_read}")
    print(f"ถูกทั้ง {N_DIGITS} หลัก:      {exact / max(n, 1):.1%}")
    print(f"ถูกหลักหน้า {N_DIGITS - ROLLING_DIGITS} หลัก:  {head_ok / max(n, 1):.1%}   <- ตัวนี้กระทบยอดเงินจริง")
    print("ถูกต่อหลัก (ซ้าย->ขวา): " + "  ".join(f"{a / max(b, 1):.0%}" for a, b in zip(pos_ok, pos_total)))
    if conf_right and conf_wrong:
        print(f"ความมั่นใจเฉลี่ย  หลักที่ถูก {sum(conf_right) / len(conf_right):.2f}   หลักที่ผิด {sum(conf_wrong) / len(conf_wrong):.2f}")
        print("\nถ้าตั้งเกณฑ์ความมั่นใจขั้นต่ำ จะตัดหลักผิด/หลักถูกได้เท่าไร:")
        for th in (0.3, 0.4, 0.5, 0.6, 0.7, 0.8):
            w = sum(c < th for c in conf_wrong) / len(conf_wrong)
            r = sum(c < th for c in conf_right) / len(conf_right)
            print(f"  < {th:.1f}: จับหลักผิดได้ {w:.0%}  แต่ตัดหลักถูกทิ้งไปด้วย {r:.0%}")
    if confusion:
        print("\nตัวเลขที่สับสนบ่อย (จริง -> อ่านได้):")
        for (t, p), c in confusion.most_common(8):
            print(f"  {t} -> {p}: {c} ครั้ง")
    if wrong_files:
        print("\nภาพที่ผิด (ไฟล์, จริง, อ่านได้):")
        for w in wrong_files[:30]:
            print("  ", *w)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "eval")
