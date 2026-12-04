"""ทดสอบ yolo_engine.py ด้วย YOLO ปลอม (ไม่ต้องมีโมเดลจริง) ตรวจเส้นทางโค้ด ไม่ได้วัดความแม่นของโมเดล"""
import os
import sys
import tempfile
import types

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.chdir(tempfile.mkdtemp())

calls = {"predict": 0}
SCRIPT = []  # แต่ละรายการ = ข้อความ 7 หลักที่ YOLO ปลอมจะ "เห็น" ในการเรียก predict ครั้งนั้น ๆ


class T:  # ทำตัวเหมือน tensor
    def __init__(self, v):
        self.v = v

    def __getitem__(self, i):
        return self

    def tolist(self):
        return self.v

    def item(self):
        return self.v


class Box:
    def __init__(self, x1, y1, x2, y2, cls, conf):
        self.xyxy, self.cls, self.conf = T([x1, y1, x2, y2]), T(cls), T(conf)


class FakeYOLO:
    names = {i: str(i) for i in range(10)}

    def __init__(self, *_a, **_k):
        pass

    def predict(self, source, conf=0.2, imgsz=640, verbose=False):
        calls["predict"] += 1
        h, w = source.shape[:2]
        text, confs = SCRIPT[min(calls["predict"] - 1, len(SCRIPT) - 1)] if SCRIPT else ("4017088", [0.9] * 7)
        boxes = [Box(100 + i * 40, h * 0.30, 130 + i * 40, h * 0.30 + 40, int(ch), confs[i]) for i, ch in enumerate(text)]
        return [types.SimpleNamespace(boxes=boxes)]


sys.modules["ultralytics"] = types.SimpleNamespace(YOLO=FakeYOLO)

import cv2  # noqa: E402
import yolo_engine as ye  # noqa: E402


def img_file(name):
    img = (np.random.rand(480, 640, 3) * 255).astype("uint8")
    cv2.imwrite(name, img)
    return name


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


# 1) 3 เฟรมเหมือนกัน: เฟรมแรกไล่ทุกมุม (360/15 = 24 ครั้ง) เฟรมถัดไปใช้มุมที่จำไว้ (1 ครั้งต่อเฟรม)
paths = [img_file(f"f{i}.jpg") for i in range(3)]
r = ye.extract_meter_reading(paths, "meter_x")
check(r["vote"]["ok"] and r["final_text"] == "4017088", f"โหวต 3 เฟรมได้ 4017088 ({r['final_text']})")
check(calls["predict"] == 24 + 1 + 1 + 3, f"จำมุมได้: เรียก YOLO {calls['predict']} ครั้ง (คาด 29 = 26 + อ่านซ้ำแบบครอบภาพ 3 เฟรม)")
check(abs(r["yolo_conf"] - 90.0) < 0.1 and r["frames_valid"] == 3, "ความมั่นใจและจำนวนเฟรมถูกต้อง")
for k in ("rotated", "yolo"):
    check(os.path.exists(r["previews"][k]) and f"meter_x_{k}" in r["previews"][k], f"preview {k} แยกตามมิเตอร์")
check(r["raw_path"] in paths and isinstance(r["selected_angle"], int), "คืนเฟรมตัวแทนและมุม")

ye.REFINE_CROP = False   # ส่วน 2-4 ใช้สคริปต์ตอบทีละครั้ง ปิดการอ่านซ้ำแบบครอบภาพไว้ก่อน

# 2) โหวตแก้เฟรมที่หลักที่ 4 ผิด (7 -> 2) ด้วยเสียงข้างมาก
calls["predict"] = 0
ye._angle_cache["meter_y"] = 0
SCRIPT[:] = [("4017088", [0.9] * 7), ("4012088", [0.8] * 7), ("4017088", [0.9] * 7)]
r = ye.extract_meter_reading(paths, "meter_y")
check(r["final_text"] == "4017088", f"เสียงข้างมากแก้เฟรมที่ผิด ({r['final_text']})")
check(3 in r["vote"]["split"] and r["vote"]["contested"] == [], "ระบุว่าหลักที่ 4 ไม่เป็นเอกฉันท์ แต่ไม่ถูกโต้แย้ง")

# 3) เจอแค่ 5 หลัก -> โหวตไม่ผ่าน ไม่คืนค่าที่ใช้บันทึก
calls["predict"] = 0
ye._angle_cache.clear()
SCRIPT[:] = [("40170", [0.9] * 5)]
r = ye.extract_meter_reading([paths[0]], "meter_z")
check(r["vote"]["ok"] is False, "5 หลัก -> โหวตไม่ผ่าน")
check(r["hint_value"] is None or r["hint_value"] == 4017.088, "คืน hint ได้ แต่ไม่ถือเป็นค่าบันทึก")

# 4) กล่องเกิน 7 (กล่องหลงที่ปลายซ้าย) -> เลือกช่วง 7 หลักที่ conf รวมสูงสุด
calls["predict"] = 0
ye._angle_cache.clear()
SCRIPT[:] = [("94017088", [0.2, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9])]
r = ye.extract_meter_reading([paths[0]], "meter_w")
check(r["vote"]["ok"] and r["final_text"] == "4017088", f"กล่องหลงถูกตัด ({r['final_text']})")

# 5) ไฟล์เสีย
open("bad.jpg", "wb").write(b"not an image")
r = ye.extract_meter_reading("bad.jpg", "meter_v")
check(r["verification_status"] == "image_not_found" and not r["vote"]["ok"], "ไฟล์ภาพเสีย -> ไม่พัง")

# 6) อ่านซ้ำแบบครอบภาพ: กล่องที่แปลงกลับต้องอยู่ในภาพเต็ม และยังได้ 7 หลัก
ye.REFINE_CROP = True
calls["predict"] = 0
ye._angle_cache["meter_r"] = 0
SCRIPT[:] = []
r = ye.extract_meter_reading([paths[0]], "meter_r")
import cv2
hh, ww = cv2.imread(paths[0]).shape[:2]
check(calls["predict"] == 2, f"ครอบภาพ: เรียก YOLO 2 ครั้ง (รอบแรก + รอบครอบ) ได้ {calls['predict']}")
check(r["vote"]["ok"] and r["final_text"] == "4017088", "ครอบภาพแล้วยังได้ 4017088")

# 7) หมุนละเอียด (deskew): แถวกล่องเอียง 25° ต้องถูกหมุนให้เป็นแนวนอน (ตรวจทิศหมุนด้วยภาพสังเคราะห์)
import numpy as np
img7 = np.zeros((480, 640, 3), np.uint8)
th = np.radians(25)
pts7 = []
for i in range(7):
    x, y = 120 + i * 55 * np.cos(th), 330 - i * 55 * np.sin(th)
    cv2.rectangle(img7, (int(x) - 14, int(y) - 20), (int(x) + 14, int(y) + 20), (255, 255, 255), -1)
    pts7.append({"x": x, "y": y})
tilt7 = ye._tilt_deg(pts7)
check(abs(tilt7 + 25) < 0.5, f"วัดความเอียงได้ {tilt7:.1f}° (คาด -25°)")
g7 = cv2.cvtColor(ye.rotate_image(img7, -tilt7), cv2.COLOR_BGR2GRAY)
cn, _ = cv2.findContours((g7 > 128).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
cy = [cv2.boundingRect(k)[1] + cv2.boundingRect(k)[3] / 2 for k in cn]
check(len(cn) == 7 and max(cy) - min(cy) < 4, "หลังหมุนตามที่วัด แถวกล่องเป็นแนวนอน")

# 8) สร้างชุดข้อมูลสอนเพิ่ม: กล่องจากโมเดล + ชนิดตัวเลขจากที่คนพิมพ์
import csv as _csv
import build_training_set as bts
ye.REFINE_CROP = False
SCRIPT[:] = [("4012088", [0.9] * 7)]      # โมเดลปลอม "อ่านผิด" หลักที่ 4
os.makedirs("imgs", exist_ok=True)
for i in range(12):
    cv2.imwrite(f"imgs/a{i}.jpg", cv2.imread(paths[0]))
with open("lab.csv", "w", newline="") as f:
    w = _csv.writer(f)
    for i in range(12):
        w.writerow([f"a{i}.jpg", "4017088"])
ye._angle_cache["train"] = 0
res = bts.build("imgs", "lab.csv", "ds")
check(res["used"] == 12 and res["wrong_before"] == 12, f"ชุดข้อมูล: ใช้ {res['used']} ภาพ นับว่าโมเดลเดิมอ่านผิด {res['wrong_before']}")
lab = open(os.path.join("ds", "labels", "train", os.listdir("ds/labels/train")[0])).read().strip().splitlines()
check(len(lab) == 7 and [int(l.split()[0]) for l in lab] == [4, 0, 1, 7, 0, 8, 8], "ป้ายกำกับใช้เลขที่คนพิมพ์ (หลักที่ 4 = 7 ไม่ใช่ 2)")
check(all(0 <= float(v) <= 1 for l in lab for v in l.split()[1:]), "พิกัดอยู่ในช่วง 0-1")
check(os.path.exists("ds/data.yaml") and len(os.listdir("ds/images/val")) >= 1, "มี data.yaml และชุด val")

# 9) รวมกับชุด Roboflow เดิม: data_merged.yaml ต้องมีทั้งชุดเดิมและภาพใหม่ (ซ้ำ 3 เท่า) และ nc ตรงกับโมเดล
os.makedirs("rf/train/images", exist_ok=True)
os.makedirs("rf/valid/images", exist_ok=True)
open("rf/data.yaml", "w").write("train: train/images\nval: valid/images\ntest: test/images\nnc: 11\n")
res = bts.build("imgs", "lab.csv", "ds2", merge_yaml="rf/data.yaml")
y = open("ds2/data_merged.yaml").read()
check(os.path.abspath("rf/train/images") in y and "images/train_x" in y and "images/val" in y, "data_merged.yaml รวมชุดเดิม + ภาพใหม่ + ภาพซ้ำ")
check(len(os.listdir("ds2/images/train_x")) == 2 * len(os.listdir("ds2/images/train")), "ภาพใหม่ถูกซ้ำเพิ่มอีก 2 ชุด (รวม 3 เท่า)")
check(all(os.path.exists(os.path.join("ds2/labels/train_x", f)) for f in [x.replace(".jpg", ".txt") for x in os.listdir("ds2/images/train_x")]), "ทุกภาพซ้ำมีป้ายกำกับคู่กัน")

print("ALL ENGINE SMOKE CHECKS PASSED")
