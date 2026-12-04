"""Smart WARI vision: YOLOv8 อ่านตัวเลขทีละหลัก + โหวตหลายเฟรม

  - รับได้ทั้งภาพเดียวหรือหลายเฟรม (burst) แล้วโหวตทีละหลัก
  - คืนค่าความมั่นใจรายหลัก ไม่ใช่แค่ค่าเฉลี่ย
  - ไฟล์ preview แยกตาม device_id (uploads/previews/<id>_*.jpg) ไม่ทับกันข้ามมิเตอร์
      rotated = ภาพสีหลังหมุน | yolo = ภาพสีครอบเฉพาะแถวเลขพร้อมกรอบ | crop = ภาพที่ YOLO "เห็นจริง" (ขาวดำปรับแสงแล้ว)
  - กล้องติดตายตัว ทิศภาพคงที่ จึงไล่หาเฉพาะมุมใกล้ BASE_ANGLE (กันภาพกลับหัวที่เลข 0/1/8 ดูเหมือนเดิม)
  - ไม่แปลง/ซ่อมตัวเลข การตัดสินใจบันทึกอยู่ที่ reading_logic.evaluate
"""
import os
import re

import cv2
import numpy as np
from ultralytics import YOLO

from reading_logic import N_DIGITS, digits_to_value, vote_digits

UPLOAD_DIR = os.getenv("UPLOAD_DIR", "uploads")
PREVIEW_DIR = f"{UPLOAD_DIR}/previews"
os.makedirs(PREVIEW_DIR, exist_ok=True)

MODEL_PATH = os.getenv("YOLO_MODEL", "best.pt")
YOLO_CONF = float(os.getenv("YOLO_CONF", "0.20"))
YOLO_IMGSZ = int(os.getenv("YOLO_IMGSZ", "640"))
USE_CLAHE = os.getenv("USE_CLAHE", "1") == "1"
ANGLE_STEP = int(os.getenv("ANGLE_STEP", "15"))
# กล้องติดตายตัว: ทิศของภาพจากกล้องคงที่ จึงไม่ควรไล่หมุนทุกทิศ (เลข 0/1/8 กลับหัวแล้วยังดูเป็นเลขเดิม ทำให้เลือกมุมผิดได้)
BASE_ANGLE = int(os.getenv("BASE_ANGLE", "0"))      # มุมตั้งต้น: 0 = ภาพจากกล้องตั้งตรง, 180 = กล้อง/ภาพกลับหัว
ANGLE_RANGE = int(os.getenv("ANGLE_RANGE", "45"))   # ไล่เฉพาะ ±ช่วงนี้รอบ BASE_ANGLE (ตั้ง 180 = ไล่ครบทุกทิศแบบเดิม)
DESKEW = os.getenv("DESKEW", "1") == "1"   # หมุนละเอียดให้แถวตัวเลขอยู่แนวนอนพอดี (นอกเหนือจากการไล่มุมทีละ ANGLE_STEP)
REFINE_CROP = os.getenv("REFINE_CROP", "1") == "1"   # ครอบเฉพาะช่องตัวเลข ขยาย แล้วอ่านซ้ำ
TOP_HALF_RATIO = float(os.getenv("DIGITS_TOP_HALF_RATIO", "0.52"))
# ชนิดเลขของแต่ละหลักมาจากคะแนนของภาพ 2 แบบ (ตำแหน่ง/มุม/กรอบยังหาจากภาพ CLAHE เหมือนเดิม):
#   mean  = เฉลี่ยคะแนนภาพ CLAHE กับภาพสีดิบ (ค่าเริ่มต้น ทนที่สุด)   color = ภาพสีอย่างเดียว   clahe = ภาพ CLAHE อย่างเดียว
# เหตุผล: บนมิเตอร์ meter_227_127 ภาพสีแม่นกว่ามาก (15/42 เทียบ 5/42) แต่บน C2 ภาพ CLAHE แม่นกว่า (8 ถูกทั้ง 3 เฟรม ภาพสีเห็นเป็น 3/9)
# ไม่มีแบบเดียวที่ดีกับทุกมิเตอร์ จึงเฉลี่ยทั้งสอง
CLASSIFY_MODE = os.getenv("CLASSIFY_MODE", "mean").lower()
SLOT_CONF = float(os.getenv("SLOT_CONF", "0.05"))          # conf ต่ำสุดที่เก็บเป็น "ตัวเลือกรอง" ของแต่ละหลัก
MIN_BRIGHTNESS = float(os.getenv("MIN_BRIGHTNESS", "12"))  # ภาพมืดกว่านี้ (เฉลี่ย 0-255) ไม่เสียเวลาอ่าน -> bad_image
FLIP_FALLBACK = os.getenv("FLIP_FALLBACK", "1") == "1"     # ไม่เจอเลขเลยในช่วงมุมปกติ ลองกลับหัว 180 องศาเป็นทางสุดท้าย

yolo_model = YOLO(MODEL_PATH)

_angle_cache = {}   # device -> มุมที่เคยอ่านครบ N หลัก


# ----------------------------------------------------------------- ภาพ
def preprocess_image(image):
    """ปรับแสงด้วย CLAHE (ปิดได้ด้วย USE_CLAHE=0 ถ้าโมเดลเทรนกับภาพสีปกติ)"""
    if not USE_CLAHE:
        return image
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if len(image.shape) == 3 else image
    enhanced = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(gray)
    return cv2.cvtColor(enhanced, cv2.COLOR_GRAY2BGR)


def rotate_image(image, angle):
    if angle == 0:
        return image
    h, w = image.shape[:2]
    cx, cy = w // 2, h // 2
    m = cv2.getRotationMatrix2D((cx, cy), -angle, 1.0)
    cos, sin = abs(m[0, 0]), abs(m[0, 1])
    nw, nh = int(h * sin + w * cos), int(h * cos + w * sin)
    m[0, 2] += nw / 2 - cx
    m[1, 2] += nh / 2 - cy
    return cv2.warpAffine(image, m, (nw, nh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


# ----------------------------------------------------------------- ตรวจจับตัวเลข
def remove_overlapping_boxes(digits, threshold=0.40):
    """ตัดกล่องที่ซ้อนกันตามแนวนอนเกินเกณฑ์ (เก็บตัวที่ conf สูงกว่า) แล้วเรียงซ้าย->ขวา"""
    kept = []
    for d in sorted(digits, key=lambda d: d["conf"], reverse=True):
        a = d["box"]
        width = a[2] - a[0]
        clash = False
        for k in kept:
            b = k["box"]
            ov = max(0, min(a[2], b[2]) - max(a[0], b[0]))
            if width > 0 and ov / width > threshold:
                clash = True
                break
        if not clash:
            kept.append(d)
    kept.sort(key=lambda d: d["x"])
    return kept


def pick_digit_window(digits, n):
    """ถ้าเจอเกิน n กล่อง (เช่น กล่องหลงที่ขอบ) เลือกช่วงติดกัน n กล่องที่ conf รวมสูงสุด"""
    if len(digits) <= n:
        return digits
    best, best_sum = digits[:n], -1.0
    for i in range(len(digits) - n + 1):
        s = sum(d["conf"] for d in digits[i:i + n])
        if s > best_sum:
            best, best_sum = digits[i:i + n], s
    return best


def _detect(img):
    results = yolo_model.predict(source=img, conf=YOLO_CONF, imgsz=YOLO_IMGSZ, verbose=False)
    raw = []
    for r in results:
        for box in r.boxes:
            name = str(yolo_model.names[int(box.cls[0].item())])
            if not name.isdigit():
                continue
            x1, y1, x2, y2 = box.xyxy[0].tolist()
            raw.append({"digit": name, "x": (x1 + x2) / 2, "y": (y1 + y2) / 2,
                        "conf": float(box.conf[0].item()), "box": [x1, y1, x2, y2]})
    return pick_digit_window(remove_overlapping_boxes(raw), N_DIGITS)


def _score(digits, img_h):
    """คะแนนเลือกมุม: ต้องอยู่ครึ่งบนของภาพ (ช่องตัวเลขของมิเตอร์น้ำ) และยิ่งครบ N หลัก conf สูงยิ่งดี"""
    count = len(digits)
    if count < 3:
        return -999.0
    ys = [d["y"] for d in digits]
    if float(np.mean(ys)) > img_h * TOP_HALF_RATIO:
        return -2000.0
    bonus = 60.0 if count == N_DIGITS else count * 3.0
    return sum(d["conf"] for d in digits) * 8.0 + bonus - float(np.var(ys)) * 0.05


def _angle_dist(a, b):
    """ระยะห่างระหว่างสองมุม (0-180 องศา) แบบวนรอบ"""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _angle_ok(angle):
    """มุมอยู่ในช่วงที่ยอมรับรอบ BASE_ANGLE หรือไม่ (ANGLE_RANGE >= 180 = ยอมทุกมุม) เผื่อมุมละเอียดจาก deskew 15 องศา"""
    if ANGLE_RANGE >= 180:
        return True
    return _angle_dist(angle, BASE_ANGLE) <= ANGLE_RANGE + 15


def _candidate_angles():
    if ANGLE_RANGE >= 180:
        return list(range(0, 360, ANGLE_STEP))
    n = ANGLE_RANGE // ANGLE_STEP
    return sorted({(BASE_ANGLE + k * ANGLE_STEP) % 360 for k in range(-n, n + 1)})


def _best_orientation(proc_img, tag):
    """คืน (มุม, ภาพที่หมุนแล้ว, digits) ลองมุมที่จำไว้ก่อน (ถ้ายังอยู่ในช่วงที่ยอมรับ) ถ้าไม่ครบ N หลักค่อยไล่มุมตามช่วง"""
    cached = _angle_cache.get(tag)
    if cached is not None and _angle_ok(cached):
        rot = rotate_image(proc_img, cached)
        digits = _detect(rot)
        if len(digits) == N_DIGITS and _score(digits, rot.shape[0]) > 0:
            return cached, rot, digits

    best = None
    for angle in _candidate_angles():
        rot = rotate_image(proc_img, angle)
        digits = _detect(rot)
        s = _score(digits, rot.shape[0])
        if best is None or s > best[3]:
            best = (angle, rot, digits, s)
    angle, rot, digits, _ = best
    if len(digits) == N_DIGITS and _angle_ok(angle):
        _angle_cache[tag] = angle
    return angle, rot, digits


def _tilt_deg(digits):
    """มุมเอียงของแถวตัวเลข (องศา, แกน y ชี้ลง) จากเส้นตรงที่ลากผ่านจุดกึ่งกลางกล่อง 0 = ตั้งตรงแนวนอน"""
    if len(digits) < 4:
        return 0.0
    xs = np.array([d["x"] for d in digits], dtype=float)
    ys = np.array([d["y"] for d in digits], dtype=float)
    if float(np.ptp(xs)) < 1.0:
        return 0.0
    slope = float(np.polyfit(xs, ys, 1)[0])
    return float(np.degrees(np.arctan(slope)))


def _deskew(proc_full, angle, digits):
    """ไล่มุมทีละ 15° ยังเหลือเอียงได้ถึง ~7° (ภาพจริงของคุณเอียงเหลือ ~25°) โมเดลเทรนกับตัวเลขตั้งตรง
    จึงวัดความเอียงของแถวกล่องแล้วหมุนเพิ่มจากภาพต้นฉบับครั้งเดียว (ไม่หมุนซ้อนหลายรอบให้ภาพเบลอ)
    คืน (มุมรวม, ภาพที่หมุน, digits) ใช้ผลใหม่เมื่อได้หลักไม่น้อยกว่าเดิมและความมั่นใจไม่แย่ลง"""
    best_angle, best_img, best_digits = angle, None, digits
    for _ in range(2):
        tilt = _tilt_deg(best_digits)
        if abs(tilt) < 2.0 or abs(tilt) > 60.0:
            break
        cand_angle = best_angle - tilt          # rotate_image(+a) หมุนตามเข็ม ภาพเอียงขึ้นขวา (tilt<0) ต้องหมุนตามเข็ม
        cand_img = rotate_image(proc_full, cand_angle)
        cand = _detect(cand_img)
        m_old = float(np.mean([d["conf"] for d in best_digits])) if best_digits else 0.0
        m_new = float(np.mean([d["conf"] for d in cand])) if cand else 0.0
        if len(cand) >= len(best_digits) and m_new >= m_old - 0.02:
            best_angle, best_img, best_digits = cand_angle, cand_img, cand
        else:
            break
    return best_angle, best_img, best_digits


def _refine(rot_proc, digits):
    """ครอบเฉพาะบริเวณช่องตัวเลขที่เจอในรอบแรก ขยายให้ใหญ่ แล้วให้ YOLO อ่านซ้ำ
    ภาพจากกล้อง VGA ตัวเลขมักเล็กมาก (สูงไม่ถึง 30 px) ขยายแล้วอ่านได้ชัดกว่า
    ใช้ผลรอบสองเมื่อครบ N หลักและความมั่นใจไม่แย่กว่ารอบแรก พิกัดกล่องแปลงกลับเป็นภาพเต็ม"""
    if not REFINE_CROP or len(digits) < 3:
        return digits
    h, w = rot_proc.shape[:2]
    bx1 = min(d["box"][0] for d in digits)
    bx2 = max(d["box"][2] for d in digits)
    by1 = min(d["box"][1] for d in digits)
    by2 = max(d["box"][3] for d in digits)
    padx = max(16, int(0.15 * (bx2 - bx1)))
    pady = max(16, int(0.60 * (by2 - by1)))
    x1, x2 = max(0, int(bx1) - padx), min(w, int(bx2) + padx)
    y1, y2 = max(0, int(by1) - pady), min(h, int(by2) + pady)
    crop = rot_proc[y1:y2, x1:x2]
    if crop.size == 0:
        return digits
    scale = min(5.0, YOLO_IMGSZ / float(max(crop.shape[:2])))
    if scale < 1.3:
        return digits   # ครอบแล้วไม่ได้ใหญ่ขึ้นเท่าไร ไม่คุ้ม
    up = cv2.resize(crop, (0, 0), fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    d2 = _detect(up)
    if len(d2) < len(digits):
        return digits
    for d in d2:
        bx = d["box"]
        d["box"] = [bx[0] / scale + x1, bx[1] / scale + y1, bx[2] / scale + x1, bx[3] / scale + y1]
        d["x"] = (d["box"][0] + d["box"][2]) / 2
        d["y"] = (d["box"][1] + d["box"][3]) / 2
    m1 = float(np.mean([d["conf"] for d in digits]))
    m2 = float(np.mean([d["conf"] for d in d2]))
    if len(d2) > len(digits) or m2 >= m1 - 0.02:
        return d2
    return digits


def frame_quality(img):
    """(ความสว่างเฉลี่ย 0-255, ความคม = variance ของ Laplacian)"""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    return float(g.mean()), float(cv2.Laplacian(g, cv2.CV_64F).var())


def _slot_scores(img, slots):
    """รัน YOLO ที่ conf ต่ำบนภาพ (สี) แล้วจัดกล่องที่ทับกับแต่ละหลักเข้าหลักนั้น
    คืน [{digit: conf สูงสุด}] ต่อหลัก = ตัวเลือกหลักและตัวเลือกรอง (เช่น 7 กับ 2 ที่ตำแหน่งเดียวกัน)"""
    res = yolo_model.predict(source=img, conf=SLOT_CONF, imgsz=YOLO_IMGSZ, verbose=False)
    dets = []
    for r in res:
        for box in r.boxes:
            name = str(yolo_model.names[int(box.cls[0].item())])
            if name.isdigit():
                x1, _, x2, _ = box.xyxy[0].tolist()
                dets.append((name, float(box.conf[0].item()), x1, x2))
    out = []
    for s in slots:
        sx1, sx2 = s["box"][0], s["box"][2]
        sw = sx2 - sx1
        cand = {}
        for name, c, x1, x2 in dets:
            ov = max(0.0, min(x2, sx2) - max(x1, sx1))
            if sw > 0 and ov / sw > 0.5:
                cand[name] = max(cand.get(name, 0.0), c)
        out.append(cand or {s["digit"]: s["conf"]})   # ภาพสีไม่เจอเลย -> ใช้ผลจากภาพ CLAHE
    return out


def _flip_orientation(proc_img):
    """ภาพกลับหัว: ลองมุมรอบ BASE_ANGLE+180 (ใช้เมื่อช่วงปกติไม่เจอเลขเลย) คืน (มุม, ภาพหมุน, digits) หรือ None"""
    n = max(ANGLE_RANGE // ANGLE_STEP, 0)
    best = None
    for k in range(-n, n + 1):
        angle = (BASE_ANGLE + 180 + k * ANGLE_STEP) % 360
        rot = rotate_image(proc_img, angle)
        digits = _detect(rot)
        s = _score(digits, rot.shape[0])
        if best is None or s > best[3]:
            best = (angle, rot, digits, s)
    if best and len(best[2]) >= 5 and best[3] > 0:
        return best[0], best[1], best[2]
    return None


def annotate(img, digits):
    """วาดกรอบสีเดียว + เลขที่อ่านได้ (ไม่แสดงคะแนนความมั่นใจ)"""
    out = img.copy()
    color = (80, 180, 60)   # BGR เขียว
    for d in digits:
        x1, y1, x2, y2 = [int(v) for v in d["box"]]
        cv2.rectangle(out, (x1, y1), (x2, y2), color, 2)
        cv2.putText(out, str(d["digit"]), (x1, max(14, y1 - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2, cv2.LINE_AA)
    return out


def _crop_zoom(img, digits, scale=2.2, pad_x=12, pad_y=26):   # pad_y พอให้ป้ายตัวเลข/คะแนนเหนือกรอบไม่ถูกตัดทิ้ง
    if not digits:
        return None
    h, w = img.shape[:2]
    x1 = max(0, int(min(d["box"][0] for d in digits)) - pad_x)
    x2 = min(w, int(max(d["box"][2] for d in digits)) + pad_x)
    y1 = max(0, int(min(d["box"][1] for d in digits)) - pad_y)
    y2 = min(h, int(max(d["box"][3] for d in digits)) + pad_y)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return None
    return cv2.resize(crop, (0, 0), fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)


def read_frame(image_path, tag):
    raw = cv2.imread(image_path)
    if raw is None:
        return None
    bright, sharp = frame_quality(raw)
    if bright < MIN_BRIGHTNESS:   # มืดสนิท/ไม่มีแสง: ไม่มีทางอ่านได้ ไม่ต้องรันโมเดล
        return {"path": image_path, "angle": 0, "boxes": [], "frame_digits": [], "mean_conf": 0.0,
                "rot_color": raw, "rot_proc": raw, "annotated_zoom": None, "crop_proc_zoom": None,
                "slot_scores": None, "bright": bright, "sharp": sharp, "dark": True, "flipped": False}
    proc_full = preprocess_image(raw)
    angle, rot_proc, digits = _best_orientation(proc_full, tag)
    flipped = False
    if len(digits) < 3 and FLIP_FALLBACK and ANGLE_RANGE < 180:
        fl = _flip_orientation(proc_full)
        if fl is not None:
            angle, rot_proc, digits = fl
            flipped = True
    if DESKEW and digits:
        a2, img2, d2 = _deskew(proc_full, angle, digits)
        if img2 is not None and (_angle_ok(a2) or flipped):   # deskew ห้ามดึงมุมออกนอกช่วง (กันพลิกกลับหัว)
            angle, rot_proc, digits = a2, img2, d2
            if len(digits) == N_DIGITS and not flipped:
                _angle_cache[tag] = angle
    digits = _refine(rot_proc, digits)
    rot_color = rotate_image(raw, angle)
    slot_scores = None
    if len(digits) == N_DIGITS:
        digits = sorted(digits, key=lambda d: d["x"])
        if CLASSIFY_MODE in ("mean", "color", "clahe"):
            views = []
            if CLASSIFY_MODE in ("mean", "color") or not USE_CLAHE:
                views.append(_slot_scores(rot_color, digits))
            if CLASSIFY_MODE in ("mean", "clahe") and USE_CLAHE:
                views.append(_slot_scores(rot_proc, digits))
            slot_scores = []
            for per_view in zip(*views):
                keys = set().union(*per_view)
                slot_scores.append({k: sum(v.get(k, 0.0) for v in per_view) / len(per_view) for k in keys})
            for d, sc in zip(digits, slot_scores):   # ชนิดเลขที่ใช้ = ตัวที่ภาพสีให้คะแนนสูงสุด
                d["digit"] = max(sc, key=sc.get)
                d["conf"] = float(sc[d["digit"]])
        else:
            slot_scores = [{d["digit"]: d["conf"]} for d in digits]
    ann_full = annotate(rot_color, digits)
    return {
        "path": image_path, "angle": angle, "boxes": digits,
        "frame_digits": [{"digit": d["digit"], "conf": d["conf"]} for d in digits],
        "mean_conf": float(np.mean([d["conf"] for d in digits])) if digits else 0.0,
        "rot_color": rot_color, "rot_proc": rot_proc,
        "annotated_zoom": _crop_zoom(ann_full, digits),
        "crop_proc_zoom": _crop_zoom(rot_proc, digits),
        "slot_scores": slot_scores, "bright": bright, "sharp": sharp, "dark": False, "flipped": flipped,
    }


# ----------------------------------------------------------------- เลือกเฟรมตัวแทน + สรุปผล
def _safe_tag(device_id):
    return re.sub(r"[^A-Za-z0-9_-]", "", device_id or "") or "default"


def _pick_representative(frames, vote):
    valid = [f for f in frames if len(f["boxes"]) == N_DIGITS]
    if vote.get("ok"):
        same = [f for f in valid if "".join(d["digit"] for d in f["boxes"]) == vote["text"]]
        return max(same or valid, key=lambda f: f["mean_conf"])
    return max(frames, key=lambda f: (len(f["boxes"]), f["mean_conf"]))


def extract_meter_reading(image_paths, device_id=None):
    """image_paths: path เดียว หรือลิสต์ path ของเฟรมในรอบเดียวกัน"""
    if isinstance(image_paths, (str, os.PathLike)):
        image_paths = [str(image_paths)]
    tag = _safe_tag(device_id)
    frames = [f for f in (read_frame(p, tag) for p in image_paths) if f is not None]

    empty_vote = {"ok": False, "reason": "อ่านไฟล์ภาพไม่ได้", "valid_frames": 0,
                  "total_frames": len(image_paths), "digits": [], "confs": [], "agree": [],
                  "contested": [], "split": []}
    if not frames:
        return {"reading": 0.0, "final_text": "", "verification_status": "image_not_found",
                "vote": empty_vote, "previews": {}, "raw_path": None, "digit_count": 0,
                "selected_angle": 0, "yolo_result": "-", "yolo_conf": 0.0,
                "frames_total": len(image_paths), "frames_valid": 0, "hint_value": None}

    if all(f.get("dark") for f in frames):
        b = max(f["bright"] for f in frames)
        vote = dict(empty_vote, reason=f"ภาพมืดเกินไป (ความสว่างเฉลี่ย {b:.0f}/255)")
        return {"reading": 0.0, "final_text": "", "verification_status": "bad_image", "vote": vote,
                "previews": {}, "raw_path": frames[0]["path"], "digit_count": 0, "selected_angle": 0,
                "yolo_result": "-", "yolo_conf": 0.0, "frames_total": len(image_paths), "frames_valid": 0,
                "hint_value": None, "quality": {"bright": [round(f["bright"], 1) for f in frames],
                                                "sharp": [round(f["sharp"], 1) for f in frames]}}

    max_sharp = max((f["sharp"] for f in frames), default=0.0) or 1.0
    weights = [0.5 + 0.5 * f["sharp"] / max_sharp for f in frames]   # เฟรมที่คมกว่าได้น้ำหนักมากกว่า
    vote = vote_digits([f["frame_digits"] for f in frames], N_DIGITS,
                       scores=[f.get("slot_scores") for f in frames], weights=weights)
    vote["total_frames"] = len(image_paths)
    rep = _pick_representative(frames, vote)

    previews = {}
    for key, img in (("rotated", rep["rot_color"]),
                     ("yolo", rep["annotated_zoom"] if rep["annotated_zoom"] is not None else rep["rot_color"]),
                     ("crop", rep["crop_proc_zoom"] if rep["crop_proc_zoom"] is not None else rep["rot_color"])):
        path = f"{PREVIEW_DIR}/{tag}_{key}.jpg"
        cv2.imwrite(path, img)
        previews[key] = path

    frame_text = "".join(d["digit"] for d in rep["boxes"])
    if vote["ok"]:
        final_text = vote["text"]
        yolo_conf = float(np.mean(vote["confs"]))
        status = "yolo_vote"
    else:
        final_text = frame_text
        yolo_conf = rep["mean_conf"]
        status = "yolo_partial" if frame_text else "failed"

    hint_value = None   # ค่าที่น่าจะเป็น ใช้แสดงในคิวตรวจทานเมื่อโหวตไม่ผ่าน (ห้ามบันทึกเอง)
    if len(final_text) == N_DIGITS and final_text.isdigit():
        hint_value = digits_to_value(final_text)

    return {
        "reading": hint_value if hint_value is not None else 0.0,
        "final_text": final_text,
        "meter_type": f"{N_DIGITS}_digits",
        "selected_angle": int(rep["angle"]),
        "yolo_result": final_text if final_text else "-",
        "yolo_conf": round(yolo_conf * 100, 1),
        "verification_status": status,
        "vote": vote,
        "digit_count": len(rep["boxes"]),
        "frames_total": len(image_paths),
        "frames_valid": vote.get("valid_frames", 0),
        "previews": previews,
        "raw_path": rep["path"],
        "hint_value": hint_value,
        "quality": {"bright": [round(f["bright"], 1) for f in frames], "sharp": [round(f["sharp"], 1) for f in frames]},
    }