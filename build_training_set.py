"""สร้างชุดข้อมูลสอนโมเดลเพิ่ม (fine-tune best.pt) จากภาพจริงของคุณ

ปัญหาที่เจอ: ตำแหน่งกล่องถูกครบ 7 หลักแล้ว แต่ "ชนิดตัวเลข" บางหลักผิดซ้ำ ๆ (7->2, 9->5) ด้วยความมั่นใจสูง
เกณฑ์ความมั่นใจจับไม่ได้ ต้องสอนโมเดลด้วยภาพจริงจากกล้องตัวนี้ งานของคุณมีแค่ "พิมพ์เลข 7 หลักที่ถูก" ต่อภาพ
สคริปต์นี้ใช้กล่องที่โมเดลหาเจอ (ตำแหน่งถูกอยู่แล้ว) แล้วใส่ชนิดตัวเลขตามที่คุณพิมพ์

ขั้นตอน
  1) เอาภาพดิบ 40+ ภาพ (จาก uploads/history/<มิเตอร์>/) ใส่โฟลเดอร์เดียว ควรมีเลขหลากหลาย ทั้งแสงดี/แย่
  2) สร้าง labels.csv:  ชื่อไฟล์,เลข7หลักที่ถูกตามที่เห็นด้วยตา  เช่น  20261015_224312.jpg,4017088
  3) python build_training_set.py <โฟลเดอร์ภาพ> labels.csv dataset [data.yaml ของ Roboflow เดิม]
     ใส่ data.yaml ของชุดข้อมูล Roboflow เดิมเป็นอาร์กิวเมนต์ที่ 4 จะได้ dataset/data_merged.yaml ที่รวมภาพเดิม + ภาพใหม่
     (สอนรวมกันดีกว่าสอนแต่ภาพใหม่ เพราะโมเดลไม่ลืมของเดิม และภาพใหม่ถูกซ้ำ 3 เท่าเพื่อให้ได้น้ำหนักพอ)
  4) สอน:  yolo detect train model=best.pt data=dataset/data_merged.yaml epochs=50 imgsz=640 batch=8 lr0=0.002 hsv_v=0.5 degrees=8 scale=0.5
  5) เอา runs/detect/train/weights/best.pt ไปตั้ง  YOLO_MODEL=<ไฟล์นั้น>  แล้ววัดผลด้วย eval_accuracy.py กับภาพที่ไม่ได้ใช้สอน

ข้อควรระวัง: ภาพของชุด Roboflow เป็นภาพสีหรือเทา ให้ตั้ง USE_CLAHE ให้ตรงกับที่เทรน (ถ้าเป็นภาพสีปกติ ใช้ USE_CLAHE=0)
ทั้งตอนรันสคริปต์นี้ และตอนรันเซิร์ฟเวอร์ ไม่เช่นนั้นภาพที่โมเดลเห็นตอนใช้งานจะไม่เหมือนตอนสอน
"""
import csv
import os
import random
import shutil
import sys

import cv2

import yolo_engine as ye
from reading_logic import N_DIGITS, INT_DIGITS, KEEP_DECIMALS

SHORT_LEN = INT_DIGITS + KEEP_DECIMALS   # ป้ายสั้นจากหน้าแอดมิน (เช่น 40174) หลักท้ายที่เหลือใช้ค่าที่โมเดลอ่านเอง


def _yaml_dirs(yaml_path):
    """อ่านบรรทัด train:/val: ของ data.yaml แบบ Roboflow (พาธสัมพัทธ์กับตำแหน่งไฟล์ yaml) คืนเป็นพาธเต็ม"""
    import re
    base = os.path.dirname(os.path.abspath(yaml_path))
    found = {}
    for line in open(yaml_path, encoding="utf-8"):
        m = re.match(r"^(train|val)\s*:\s*(.+?)\s*$", line)
        if m:
            found[m.group(1)] = os.path.normpath(os.path.join(base, m.group(2).strip("'\"")))
    return found


def build(folder, labels_csv, out_dir="dataset", val_ratio=0.2, seed=7, tag="train", merge_yaml=None, repeat=3):
    rows = []
    with open(labels_csv, encoding="utf-8-sig") as f:
        for r in csv.reader(f):
            if len(r) >= 2 and r[1].strip().isdigit() and len(r[1].strip()) in (N_DIGITS, SHORT_LEN):
                rows.append((r[0].strip(), r[1].strip()))
    if not rows:
        raise SystemExit(f"ไม่พบแถวที่ใช้ได้ใน {labels_csv} (ต้องเป็น ชื่อไฟล์,เลข {N_DIGITS} หรือ {SHORT_LEN} หลัก)")

    name_to_id = {str(n): int(i) for i, n in ye.yolo_model.names.items() if str(n).isdigit()}
    if len(name_to_id) < 10:
        raise SystemExit("โมเดลนี้ไม่มีคลาสตัวเลขครบ 0-9 จึงใช้สร้างชุดข้อมูลแบบนี้ไม่ได้")

    random.Random(seed).shuffle(rows)
    n_val = max(1, int(len(rows) * val_ratio)) if len(rows) >= 10 else 0
    split_of = {name: ("val" if i < n_val else "train") for i, (name, _) in enumerate(rows)}

    for sp in ("train", "val"):
        for sub in ("images", "labels"):
            os.makedirs(os.path.join(out_dir, sub, sp), exist_ok=True)

    used = skipped = wrong_before = 0
    skipped_files = []
    for name, truth in rows:
        path = os.path.join(folder, name)
        fr = ye.read_frame(path, tag) if os.path.exists(path) else None
        if fr is None or len(fr["boxes"]) != N_DIGITS:
            skipped += 1
            skipped_files.append((name, 0 if fr is None else len(fr["boxes"])))
            continue
        boxes = sorted(fr["boxes"], key=lambda d: d["x"])
        img = fr["rot_proc"]          # ภาพที่โมเดลเห็นตอนใช้งานจริง (หมุน/ปรับแสงแล้ว)
        h, w = img.shape[:2]
        if len(truth) < N_DIGITS:   # ป้ายสั้น: หลักท้ายที่ไม่ได้ระบุใช้ค่าที่โมเดลอ่านได้ (pseudo-label)
            truth = truth + "".join(b["digit"] for b in boxes)[len(truth):]
        if "".join(b["digit"] for b in boxes) != truth:
            wrong_before += 1
        lines = []
        for b, ch in zip(boxes, truth):
            x1, y1, x2, y2 = b["box"]
            x1, x2 = max(0.0, x1), min(float(w), x2)
            y1, y2 = max(0.0, y1), min(float(h), y2)
            lines.append(f"{name_to_id[ch]} {(x1 + x2) / 2 / w:.6f} {(y1 + y2) / 2 / h:.6f} "
                         f"{(x2 - x1) / w:.6f} {(y2 - y1) / h:.6f}")
        sp = split_of[name]
        stem = os.path.splitext(name)[0]
        cv2.imwrite(os.path.join(out_dir, "images", sp, stem + ".jpg"), img)
        with open(os.path.join(out_dir, "labels", sp, stem + ".txt"), "w") as f:
            f.write("\n".join(lines) + "\n")
        used += 1

    if used and not os.listdir(os.path.join(out_dir, "images", "val")):
        # ภาพน้อยมาก: ใช้ชุดเดียวกันเป็น val เพื่อให้เทรนรันได้ (ผลวัดจะไม่เป็นกลาง)
        for sub, ext in (("images", ".jpg"), ("labels", ".txt")):
            for fn in os.listdir(os.path.join(out_dir, sub, "train")):
                shutil.copy(os.path.join(out_dir, sub, "train", fn), os.path.join(out_dir, sub, "val", fn))

    names_yaml = "\n".join(f"  {int(i)}: '{n}'" for i, n in sorted(ye.yolo_model.names.items(), key=lambda kv: int(kv[0])))
    with open(os.path.join(out_dir, "data.yaml"), "w", encoding="utf-8") as f:
        f.write(f"path: {os.path.abspath(out_dir)}\ntrain: images/train\nval: images/val\nnames:\n{names_yaml}\n")

    if merge_yaml:
        old = _yaml_dirs(merge_yaml)
        if "train" not in old:
            raise SystemExit(f"ไม่พบบรรทัด train: ใน {merge_yaml}")
        own_train = os.path.abspath(os.path.join(out_dir, "images", "train"))
        own_val = os.path.abspath(os.path.join(out_dir, "images", "val"))
        # ซ้ำภาพใหม่ `repeat` เท่าเพื่อให้มีน้ำหนักเทียบกับชุดเดิมที่ใหญ่กว่า (ใช้ symlink-free copy ชื่อไม่ซ้ำ)
        rep_dir = os.path.abspath(os.path.join(out_dir, "images", "train_x"))
        rep_lbl = os.path.abspath(os.path.join(out_dir, "labels", "train_x"))
        os.makedirs(rep_dir, exist_ok=True)
        os.makedirs(rep_lbl, exist_ok=True)
        for fn in os.listdir(own_train):
            stem, ext = os.path.splitext(fn)
            for k in range(1, repeat):
                shutil.copy(os.path.join(own_train, fn), os.path.join(rep_dir, f"{stem}_r{k}{ext}"))
                shutil.copy(os.path.join(out_dir, "labels", "train", stem + ".txt"), os.path.join(rep_lbl, f"{stem}_r{k}.txt"))
        trains = [old["train"], own_train] + ([rep_dir] if repeat > 1 else [])
        vals = [old.get("val", old["train"]), own_val]
        names_block = names_yaml
        with open(os.path.join(out_dir, "data_merged.yaml"), "w", encoding="utf-8") as f:
            f.write("train:\n" + "".join(f"  - {t}\n" for t in trains)
                    + "val:\n" + "".join(f"  - {v}\n" for v in vals)
                    + f"nc: {len(ye.yolo_model.names)}\nnames:\n{names_block}\n")
        print("สร้าง", os.path.join(out_dir, "data_merged.yaml"), "(รวมชุด Roboflow เดิม + ภาพใหม่)")
    print(f"ใช้ได้ {used} ภาพ  ข้าม {skipped} ภาพ (หากล่องไม่ครบ {N_DIGITS})")
    print(f"ในนั้นโมเดลเดิมอ่านผิด {wrong_before} ภาพ  <- ภาพกลุ่มนี้คือสิ่งที่โมเดลจะได้เรียนรู้มากที่สุด")
    for n, c in skipped_files[:10]:
        print(f"  ข้าม {n}: เจอกล่อง {c} ")
    if used < 30:
        print("คำเตือน: ภาพน้อยกว่า 30 โมเดลอาจจำเฉพาะภาพชุดนี้ ควรเพิ่มภาพที่เลขต่างกันและแสงต่างกัน")
    return {"used": used, "skipped": skipped, "wrong_before": wrong_before}


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    build(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "dataset",
          merge_yaml=sys.argv[4] if len(sys.argv) > 4 else None)
