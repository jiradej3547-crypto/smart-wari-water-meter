"""Smart WARI: บันทึกค่ามิเตอร์ที่ผ่านการตรวจ, ค่า/ภาพต้นเดือน, คิวตรวจทาน, แก้ค่าโดยแอดมิน, API หน้าเทียบภาพ

ลำดับของ save_reading
  โหวตหลายเฟรม -> reading_logic.decide (อัตโนมัติ ไม่ต้องมีคนตรวจ) -> ผ่าน: บันทึกลง water_readings
                                          -> ไม่ผ่าน: เก็บรูป+เหตุผลลง reading_review (รอเจ้าหน้าที่ยืนยัน)
ค่าที่ไม่ผ่านจะไม่เข้า water_readings จึงไม่ทำให้กราฟ/ยอดเงินเพี้ยน

การเก็บรูป (ไม่ให้พื้นที่โตตามเวลา: ใช้ชื่อไฟล์คงที่ต่อมิเตอร์แล้วเขียนทับ)
  uploads/current/<id>.jpg (+_yolo)   ภาพของค่าล่าสุดที่ผ่านการตรวจ  เขียนทับทุกครั้งที่บันทึกค่าใหม่
  uploads/baseline/<id>.jpg (+_yolo)  ภาพต้นเดือน  เขียนทับเดือนละครั้ง
  uploads/review/<id>_<n>.jpg         ภาพรอตรวจ  ลบเมื่อเจ้าหน้าที่จัดการแล้ว และเก็บค้างได้ไม่เกิน REVIEW_KEEP ต่อมิเตอร์
  uploads/training/...                ภาพที่แอดมินแก้ค่า/ยืนยันค่า เก็บถาวรให้นักพัฒนานำไปสอน AI ต่อ (โตเฉพาะตอนมีการแก้)
"""
import csv
import io
import json
import math
import os
import shutil
import zipfile
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Form
from fastapi.responses import Response
from pydantic import BaseModel

import reading_logic as rl

router = APIRouter()
_get_db = _get_price = _ensure = None
_dir = "uploads"

MONTH_START = "date_trunc('month', CURRENT_DATE)::date"
REVIEW_KEEP = int(os.getenv("REVIEW_KEEP_PER_METER", "5"))
AUTO_SAMPLE_KEEP = int(os.getenv("AUTO_SAMPLE_KEEP_PER_METER", "20"))   # ภาพที่ระบบแก้เอง เก็บไว้สอนต่อเครื่องละไม่เกินนี้
REVIEW_TTL_DAYS = int(os.getenv("REVIEW_TTL_DAYS", "3"))                # รายการรอตรวจที่ไม่มีใครแตะเกินกี่วันให้ปิดเอง

# เกณฑ์ระดับการใช้น้ำรายเดือน (m³) และเกณฑ์ตรวจจับน้ำพุ่ง  ผู้ดูแลแก้ได้จากหน้า dashboard (เก็บใน system_settings)
ALERT_DEFAULTS = {
    "tier_normal_min": 20.0,     # ตั้งแต่ค่านี้ = ปกติ  (ต่ำกว่า = ต่ำ)
    "tier_high_min": 50.0,       # ตั้งแต่ค่านี้ = สูง
    "tier_critical_min": 80.0,   # มากกว่าค่านี้ = วิกฤต
    "spike_min_m3_day": 5.0,     # ใช้อย่างน้อยกี่ m³/วัน ถึงจะนับว่าพุ่ง
    "spike_ratio": 3.0,          # และมากกว่าค่าเฉลี่ยรายวันปกติของบ้านนั้นกี่เท่า
}


def setup(get_db, get_price, upload_dir, ensure_meter):
    global _get_db, _get_price, _ensure, _dir
    _get_db, _get_price, _ensure, _dir = get_db, get_price, ensure_meter, upload_dir
    for sub in ("current", "baseline", "review", "training"):
        os.makedirs(f"{_dir}/{sub}", exist_ok=True)
    conn = _get_db()
    cur = conn.cursor()
    for sql in (
        "ALTER TABLE meters ADD COLUMN IF NOT EXISTS initial_reading NUMERIC(10,3)",
        "ALTER TABLE meters ADD COLUMN IF NOT EXISTS battery_pct REAL",
        "ALTER TABLE meters ADD COLUMN IF NOT EXISTS battery_v REAL",
        "ALTER TABLE meters ADD COLUMN IF NOT EXISTS battery_at TIMESTAMP",
        # คำสั่งที่ฝากไว้ให้บอร์ดมารับตอนตื่นมาส่งภาพ (บอร์ดหลับลึก รับคำสั่งตอนหลับไม่ได้)
        "ALTER TABLE meters ADD COLUMN IF NOT EXISTS pending_command VARCHAR(30)",
        "ALTER TABLE meters ADD COLUMN IF NOT EXISTS command_at TIMESTAMP",
        "ALTER TABLE meters ADD COLUMN IF NOT EXISTS command_sent_at TIMESTAMP",
        "ALTER TABLE meters ADD COLUMN IF NOT EXISTS command_ack_at TIMESTAMP",
        "ALTER TABLE water_readings ADD COLUMN IF NOT EXISTS ocr_digits INTEGER",
        "ALTER TABLE water_readings ADD COLUMN IF NOT EXISTS digit_confs TEXT",
        "ALTER TABLE water_readings ADD COLUMN IF NOT EXISTS annotated_path VARCHAR(255)",
        "ALTER TABLE water_readings ADD COLUMN IF NOT EXISTS frames_used INTEGER",
        "ALTER TABLE water_readings ADD COLUMN IF NOT EXISTS note TEXT",
        "ALTER TABLE water_readings ADD COLUMN IF NOT EXISTS flags TEXT",
        "ALTER TABLE water_readings ADD COLUMN IF NOT EXISTS corrected_from NUMERIC(10,3)",
        "ALTER TABLE water_readings ADD COLUMN IF NOT EXISTS corrected_at TIMESTAMP",
        """CREATE TABLE IF NOT EXISTS system_settings (
               setting_key VARCHAR(50) PRIMARY KEY,
               setting_val VARCHAR(100) NOT NULL,
               description TEXT,
               updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS meter_baseline (
               device_id VARCHAR(50) NOT NULL,
               period_start DATE NOT NULL,
               reading_id INTEGER,
               reading_val NUMERIC(10,3) NOT NULL,
               image_path VARCHAR(255),
               annotated_path VARCHAR(255),
               confidence NUMERIC(5,2),
               digit_confs TEXT,
               recorded_at TIMESTAMP,
               source VARCHAR(30),
               created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
               PRIMARY KEY (device_id, period_start))""",
        """CREATE TABLE IF NOT EXISTS reading_review (
               review_id SERIAL PRIMARY KEY,
               device_id VARCHAR(50) NOT NULL,
               candidate_val NUMERIC(10,3),
               raw_text VARCHAR(20),
               confidence NUMERIC(5,2),
               digit_confs TEXT,
               image_path VARCHAR(255),
               annotated_path VARCHAR(255),
               reason TEXT,
               status VARCHAR(12) DEFAULT 'pending',
               created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
               resolved_at TIMESTAMP,
               resolved_val NUMERIC(10,3))""",
        "CREATE INDEX IF NOT EXISTS idx_review_pending ON reading_review (device_id, status)",
        # ตัวอย่างสอน AI: ภาพที่แอดมินแก้ค่า (corrected) หรือยืนยันค่าจากคิวตรวจ (confirmed) พร้อมเลขที่ถูกต้อง
        """CREATE TABLE IF NOT EXISTS reading_corrections (
               correction_id SERIAL PRIMARY KEY,
               device_id VARCHAR(50) NOT NULL,
               reading_id INTEGER,
               review_id INTEGER,
               kind VARCHAR(12) NOT NULL,
               old_val NUMERIC(10,3),
               new_val NUMERIC(10,3) NOT NULL,
               old_text VARCHAR(20),
               label_text VARCHAR(10) NOT NULL,
               digit_confs TEXT,
               image_path VARCHAR(255),
               note TEXT,
               corrected_by VARCHAR(50) DEFAULT 'admin',
               created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
               exported_at TIMESTAMP)""",
    ):
        cur.execute(sql)
    conn.commit()
    cur.close()
    conn.close()


# ----------------------------------------------------------------- ไฟล์รูป
def _copy(src, dst):
    """คัดลอกทับไฟล์ปลายทาง คืน dst ถ้าสำเร็จ (ไม่มีต้นทางคืน None)"""
    if not src or not os.path.exists(src):
        return None
    if os.path.abspath(src) == os.path.abspath(dst):
        return dst
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    shutil.copyfile(src, dst)
    return dst


def _cur_paths(device_id):
    return f"{_dir}/current/{device_id}.jpg", f"{_dir}/current/{device_id}_yolo.jpg"


def _base_paths(device_id):
    return f"{_dir}/baseline/{device_id}.jpg", f"{_dir}/baseline/{device_id}_yolo.jpg"


def _delete_files(*paths):
    """ลบเฉพาะไฟล์ใน review/ และ history/ (ภาพชั่วคราว) ไม่แตะ current/baseline/training"""
    for p in paths:
        if not p:
            continue
        norm = p.replace("\\", "/")
        if not (norm.startswith(f"{_dir}/review/") or norm.startswith(f"{_dir}/history/")):
            continue
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass


def _trunc(v):
    """ตัด (ไม่ปัด) ให้เหลือทศนิยมตามที่ระบบเก็บจริง"""
    f = 10 ** rl.KEEP_DECIMALS
    return round(math.floor(float(v) * f + 1e-6) / f, 3)


def _label_text(val):
    """เลขที่ใช้เป็นป้ายสอน AI: เลขเต็ม 4 หลัก + ทศนิยมที่ระบบเก็บ (เช่น 4017.4 -> 40174)"""
    k = rl.KEEP_DECIMALS
    if k == 0:
        return f"{int(val):0{rl.INT_DIGITS}d}"
    return f"{val:0{rl.INT_DIGITS + 1 + k}.{k}f}".replace(".", "")


# ----------------------------------------------------------------- เกณฑ์ระดับ/น้ำพุ่ง
def alert_settings() -> dict:
    st = dict(ALERT_DEFAULTS)
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("SELECT setting_key, setting_val FROM system_settings WHERE setting_key = ANY(%s)",
                    (list(ALERT_DEFAULTS),))
        for r in cur.fetchall():
            try:
                st[r["setting_key"]] = float(r["setting_val"])
            except (TypeError, ValueError):
                pass
        cur.close()
        conn.close()
    except Exception:
        pass
    return st


def tier_of(usage, st) -> str:
    usage = float(usage or 0)
    if usage > st["tier_critical_min"]:
        return "critical"
    if usage >= st["tier_high_min"]:
        return "high"
    if usage >= st["tier_normal_min"]:
        return "normal"
    return "low"


def tier_text(key, st) -> str:
    n, h, c = st["tier_normal_min"], st["tier_high_min"], st["tier_critical_min"]
    return {"critical": f"วิกฤต (>{c:g} m³)", "high": f"สูง ({h:g}-{c:g} m³)",
            "normal": f"ปกติ ({n:g}-{h:g} m³)", "low": f"ต่ำ (<{n:g} m³)"}[key]


def _rate(v_to, t_to, v_from, t_from, min_days):
    days = (t_to - t_from).total_seconds() / 86400.0
    if days < min_days:
        return None
    return max(float(v_to) - float(v_from), 0.0) / days


def usage_alerts(cur, st=None) -> dict:
    """ตรวจน้ำพุ่งรายบ้าน: อัตราใช้ล่าสุด (m³/วัน) เทียบกับค่าปกติของบ้านนั้นในช่วง 7 วันก่อนหน้า
    พุ่ง = อัตราล่าสุด >= spike_min_m3_day และ >= spike_ratio เท่าของค่าปกติ (ถ้ายังไม่มีประวัติพอ ใช้เกณฑ์ขั้นต่ำอย่างเดียว)
    ไม่แจ้งถ้าอุปกรณ์ไม่ส่งข้อมูลเกิน 2 วัน (ข้อมูลเก่าเกินจะเตือนซ้ำไปเรื่อย ๆ)"""
    st = st or alert_settings()
    cur.execute("""
        SELECT m.device_id, l.val AS latest, l.t AS latest_t, (l.t >= NOW() - INTERVAL '2 days') AS fresh,
               p.val AS prev_val, p.t AS prev_t, e.val AS first_val, e.t AS first_t
        FROM meters m
        JOIN LATERAL (SELECT reading_val AS val, recorded_at AS t FROM water_readings
                      WHERE device_id = m.device_id ORDER BY recorded_at DESC, reading_id DESC LIMIT 1) l ON TRUE
        LEFT JOIN LATERAL (SELECT reading_val AS val, recorded_at AS t FROM water_readings
                      WHERE device_id = m.device_id AND recorded_at <= l.t - INTERVAL '24 hours'
                      ORDER BY recorded_at DESC, reading_id DESC LIMIT 1) p ON TRUE
        LEFT JOIN LATERAL (SELECT reading_val AS val, recorded_at AS t FROM water_readings
                      WHERE device_id = m.device_id AND recorded_at >= l.t - INTERVAL '8 days'
                      ORDER BY recorded_at ASC, reading_id ASC LIMIT 1) e ON TRUE""")
    out = {}
    for r in cur.fetchall():
        recent = base = None
        if r["prev_val"] is not None:
            recent = _rate(r["latest"], r["latest_t"], r["prev_val"], r["prev_t"], 0.2)
            if r["first_val"] is not None and r["prev_t"] > r["first_t"]:
                base = _rate(r["prev_val"], r["prev_t"], r["first_val"], r["first_t"], 1.0)
        elif r["first_val"] is not None:
            recent = _rate(r["latest"], r["latest_t"], r["first_val"], r["first_t"], 0.25)
        alert = bool(r["fresh"] and recent is not None and recent >= st["spike_min_m3_day"]
                     and (base is None or recent >= st["spike_ratio"] * max(base, 0.5)))
        text = ""
        if alert:
            text = f"ใช้น้ำ ≈{recent:.1f} m³/วัน" + (f" (ปกติ ≈{base:.1f})" if base is not None else "")
        out[r["device_id"]] = {"rate_day": None if recent is None else round(recent, 1),
                               "base_day": None if base is None else round(base, 1),
                               "alert": alert, "alert_text": text}
    return out


class AlertSettingsModel(BaseModel):
    tier_normal_min: float
    tier_high_min: float
    tier_critical_min: float
    spike_min_m3_day: Optional[float] = None
    spike_ratio: Optional[float] = None


@router.get("/api/admin/alert-settings")
def get_alert_settings():
    return alert_settings()


def set_alert_settings(body: AlertSettingsModel):
    """บันทึกเกณฑ์ระดับการใช้น้ำ (route อยู่ใน main.py เพราะต้องตรวจโทเคน dev)"""
    v = {k: x for k, x in body.dict().items() if x is not None}
    if not (0 < v["tier_normal_min"] < v["tier_high_min"] < v["tier_critical_min"]):
        return {"status": "error", "message": "ต้องเรียงจากน้อยไปมาก: ปกติ < สูง < วิกฤต และมากกว่า 0"}
    if v.get("spike_min_m3_day", 1) <= 0 or v.get("spike_ratio", 1) < 1:
        return {"status": "error", "message": "เกณฑ์น้ำพุ่งต้องมากกว่า 0 และจำนวนเท่าต้องไม่ต่ำกว่า 1"}
    try:
        conn = _get_db()
        cur = conn.cursor()
        for k, val in v.items():
            cur.execute("""INSERT INTO system_settings (setting_key, setting_val, description, updated_at)
                           VALUES (%s, %s, 'alert threshold', CURRENT_TIMESTAMP)
                           ON CONFLICT (setting_key) DO UPDATE
                           SET setting_val = EXCLUDED.setting_val, updated_at = CURRENT_TIMESTAMP""",
                        (k, f"{val:g}"))
        conn.commit()
        cur.close()
        conn.close()
        return {"status": "success", "message": "บันทึกเกณฑ์แล้ว", "settings": alert_settings()}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ----------------------------------------------------------------- ต้นเดือน
def ensure_baseline(cur, device_id):
    """ต้นเดือน = ค่าที่ผ่านการตรวจครั้งสุดท้ายก่อนวันที่ 1 (ใกล้เที่ยงคืนมากที่สุด)
    ถ้าไม่มี ใช้ค่าแรกของเดือนนี้ สร้างครั้งเดียวต่อเดือนแล้วล็อกไว้ ภาพต้นเดือนคัดลอกไปเขียนทับ baseline/<id>.jpg"""
    cur.execute(f"SELECT 1 FROM meter_baseline WHERE device_id=%s AND period_start={MONTH_START}", (device_id,))
    if cur.fetchone():
        return
    cols = "reading_id, reading_val, image_path, annotated_path, confidence, digit_confs, recorded_at"
    cur.execute(f"""SELECT {cols} FROM water_readings
                    WHERE device_id=%s AND recorded_at < date_trunc('month', CURRENT_DATE)
                    ORDER BY recorded_at DESC, reading_id DESC LIMIT 1""", (device_id,))
    row, source = cur.fetchone(), "prev_month_last"
    if not row:
        cur.execute(f"""SELECT {cols} FROM water_readings
                        WHERE device_id=%s AND recorded_at >= date_trunc('month', CURRENT_DATE)
                        ORDER BY recorded_at ASC, reading_id ASC LIMIT 1""", (device_id,))
        row, source = cur.fetchone(), "first_of_month"
    if not row:
        return
    bi, ba = _base_paths(device_id)
    img = _copy(row["image_path"], bi)
    ann = _copy(row["annotated_path"], ba)
    for dst, got in ((bi, img), (ba, ann)):   # ไม่มีภาพของค่านี้แล้ว ห้ามเหลือภาพเดือนก่อนค้างให้เข้าใจผิด
        if not got and os.path.exists(dst):
            os.remove(dst)
    cur.execute(f"""INSERT INTO meter_baseline
                    (device_id, period_start, reading_id, reading_val, image_path, annotated_path,
                     confidence, digit_confs, recorded_at, source)
                    VALUES (%s, {MONTH_START}, %s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (device_id, period_start) DO NOTHING""",
                (device_id, row["reading_id"], row["reading_val"], img, ann,
                 row["confidence"], row["digit_confs"], row["recorded_at"], source))


# ----------------------------------------------------------------- บันทึกค่า
def _digit_json(vote):
    if not vote or not vote.get("ok"):
        return None
    return json.dumps([{"d": d, "c": round(c, 3)} for d, c in zip(vote["digits"], vote["confs"])])


def _verdict_json(verdict):
    """ความสนับสนุนจากภาพของแต่ละหลักที่ decide() เลือกจริง (ไม่ใช่ผลโหวตดิบ)"""
    if verdict is None or not verdict.text or not verdict.confs:
        return None
    return json.dumps([{"d": d, "c": round(c, 3)} for d, c in zip(verdict.text, verdict.confs)])


def _trim_reviews(cur, device_id):
    """เก็บรายการรอตรวจของมิเตอร์หนึ่งไว้ไม่เกิน REVIEW_KEEP รายการล่าสุด ที่เก่ากว่าหมดอายุและลบรูปทิ้ง"""
    cur.execute("""SELECT review_id, image_path, annotated_path FROM reading_review
                   WHERE device_id=%s AND status IN ('pending','held')
                   ORDER BY created_at DESC, review_id DESC OFFSET %s""", (device_id, REVIEW_KEEP))
    for r in cur.fetchall():
        _delete_files(r["image_path"], r["annotated_path"])
        cur.execute("UPDATE reading_review SET status='expired', resolved_at=NOW(), image_path=NULL, "
                    "annotated_path=NULL WHERE review_id=%s", (r["review_id"],))


def _supersede_reviews(cur, device_id):
    """มีค่าที่ผ่านการตรวจใหม่แล้ว -> รายการรอตรวจที่เก่ากว่าของมิเตอร์นี้ไม่ต้องให้คนทำอะไรอีก (ปิดอัตโนมัติ ลบรูป)
    และปิดรายการที่ค้างเกิน REVIEW_TTL_DAYS วัน"""
    cur.execute("""SELECT review_id, image_path, annotated_path FROM reading_review
                   WHERE device_id=%s AND status IN ('pending','held')""", (device_id,))
    for r in cur.fetchall():
        _delete_files(r["image_path"], r["annotated_path"])
        cur.execute("UPDATE reading_review SET status='superseded', resolved_at=NOW(), image_path=NULL, "
                    "annotated_path=NULL WHERE review_id=%s", (r["review_id"],))
    cur.execute("""SELECT review_id, image_path, annotated_path FROM reading_review
                   WHERE status IN ('pending','held') AND created_at < NOW() - make_interval(days => %s)""", (REVIEW_TTL_DAYS,))
    for r in cur.fetchall():
        _delete_files(r["image_path"], r["annotated_path"])
        cur.execute("UPDATE reading_review SET status='expired', resolved_at=NOW(), image_path=NULL, "
                    "annotated_path=NULL WHERE review_id=%s", (r["review_id"],))


def _auto_sample(cur, device_id, reading_id, val, text, digit_confs, src_image, note):
    """ระบบแก้หลักที่อ่านผิดเอง -> เก็บภาพไว้เป็นตัวอย่างสอน (kind='auto') จำกัดจำนวนและไม่เก็บถี่เกิน 30 นาที"""
    cur.execute("""SELECT COUNT(*) AS n, MAX(created_at) > NOW() - INTERVAL '30 minutes' AS recent
                   FROM reading_corrections WHERE device_id=%s AND kind='auto'""", (device_id,))
    c = cur.fetchone()
    if c["recent"] or not src_image:
        return
    if int(c["n"]) >= AUTO_SAMPLE_KEEP:
        cur.execute("""SELECT correction_id, image_path FROM reading_corrections WHERE device_id=%s AND kind='auto'
                       ORDER BY created_at ASC LIMIT %s""", (device_id, int(c["n"]) - AUTO_SAMPLE_KEEP + 1))
        for o in cur.fetchall():
            try:
                if o["image_path"] and os.path.isfile(o["image_path"]):
                    os.remove(o["image_path"])
            except OSError:
                pass
            cur.execute("DELETE FROM reading_corrections WHERE correction_id=%s", (o["correction_id"],))
    old = float(int(text) / 10 ** (rl.N_DIGITS - rl.INT_DIGITS)) if text.isdigit() and len(text) == rl.N_DIGITS else None
    _save_sample(cur, device_id=device_id, reading_id=reading_id, review_id=None, kind="auto", old_val=old,
                 new_val=val, old_text=text, digit_confs=digit_confs, src_image=src_image, note=note)


def save_reading(device_id, result, raw_path, lat=None, lng=None, initial=None) -> dict:
    vote = result.get("vote") or {}
    text = str(result.get("final_text") or "")
    if result.get("verification_status") == "bad_image":
        # ภาพมืด/ไม่มีแสง: ไม่ใช่ปัญหาของโมเดลและไม่มีอะไรให้ตรวจ ไม่บันทึก รอบถัดไปค่อยอ่านใหม่
        return {"saved": False, "status": "bad_image", "note": vote.get("reason") or "ภาพมืดเกินไป",
                "flags": ["bad_image"]}
    try:
        _ensure(device_id, lat, lng)
        conn = _get_db()
        cur = conn.cursor()
        if initial is not None:   # เติมครั้งแรกเท่านั้น ไม่เขียนทับค่าเดิม
            initial = round(min(max(initial, 0.0), 9999.999), 3)
            cur.execute("UPDATE meters SET initial_reading=%s WHERE device_id=%s AND initial_reading IS NULL",
                        (initial, device_id))
        cur.execute("SELECT initial_reading FROM meters WHERE device_id=%s", (device_id,))
        m = cur.fetchone()
        init_val = float(m["initial_reading"]) if m and m["initial_reading"] is not None else None
        cur.execute("""SELECT reading_val, EXTRACT(EPOCH FROM (NOW() - recorded_at)) / 3600.0 AS hrs
                       FROM water_readings WHERE device_id=%s
                       ORDER BY recorded_at DESC, reading_id DESC LIMIT 1""", (device_id,))
        last = cur.fetchone()
        prev_val = float(last["reading_val"]) if last else None
        hours = float(last["hrs"]) if last else None

        verdict = rl.decide(vote, prev_val, hours, init_val)

        yolo_src = (result.get("previews") or {}).get("yolo")
        # ภาพที่แสดงบนเว็บ = ภาพที่หมุนตรงแล้ว (ถ้าไม่มี ใช้ภาพดิบ); ภาพดิบเก็บไว้ใช้เป็นตัวอย่างเทรนเหมือนเดิม
        rot_src = (result.get("previews") or {}).get("rotated")
        show_src = rot_src if rot_src and os.path.isfile(rot_src) else raw_path
        confs_json = _verdict_json(verdict) or _digit_json(vote)
        conf_pct = result.get("yolo_conf", 0.0)
        if verdict.accept and verdict.confs:
            conf_pct = round(sum(verdict.confs) / len(verdict.confs) * 100, 1)   # ความสนับสนุนจากภาพของค่าที่บันทึกจริง

        if verdict.accept:
            # 1) ถ้าเดือนนี้ยังไม่มีต้นเดือน ให้เก็บภาพของค่าล่าสุดเดือนก่อนไว้ "ก่อน" ที่ภาพ current จะถูกเขียนทับ
            ensure_baseline(cur, device_id)
            # 2) เขียนทับภาพ current ของมิเตอร์นี้ (พื้นที่ไม่โตตามจำนวนรอบที่ถ่าย)
            ci, ca = _cur_paths(device_id)
            img = _copy(show_src, ci)
            ann = _copy(yolo_src, ca)
            cur.execute("""INSERT INTO water_readings
                           (device_id, reading_val, raw_text, confidence, angle_used, image_path,
                            ocr_digits, digit_confs, annotated_path, frames_used, note, flags)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING reading_id""",
                        (device_id, verdict.value, text[:20], conf_pct, result.get("selected_angle", 0), img,
                         result.get("digit_count", 0), confs_json, ann, vote.get("valid_frames"), verdict.note,
                         ",".join(verdict.flags) or None))
            rid = cur.fetchone()["reading_id"]
            # 3) แถวเก่าไม่มีภาพของตัวเองอีกต่อไป (ไฟล์ถูกเขียนทับแล้ว) ไม่ให้ประวัติชี้ไปภาพของค่าอื่น
            cur.execute("UPDATE water_readings SET image_path=NULL, annotated_path=NULL "
                        "WHERE device_id=%s AND reading_id<>%s AND image_path=%s", (device_id, rid, ci))
            ensure_baseline(cur, device_id)   # ยังไม่มีค่าเดือนก่อน -> ค่าแรกของเดือน = ภาพนี้
            _supersede_reviews(cur, device_id)
            if "snapped" in verdict.flags or "constrained" in verdict.flags:
                _auto_sample(cur, device_id, rid, verdict.value, text, confs_json, img, verdict.note)
            conn.commit()
            cur.close()
            conn.close()
            return {"saved": True, "status": "ok", "note": verdict.note, "reading": verdict.value,
                    "display": f"{verdict.value:08.3f}", "reading_id": rid, "flags": verdict.flags}

        cand = verdict.candidate if verdict.candidate is not None else result.get("hint_value")
        # ระบบตัดสินเองแล้วว่า "ยังไม่บันทึก" (status='held') ไม่ต้องมีใครมายืนยัน: เก็บไว้เป็นบันทึกวินิจฉัยสั้น ๆ
        # รอบถัดไปที่อ่านได้ค่าที่รับได้จะปิดรายการเก่าเองใน _supersede_reviews
        cur.execute("""INSERT INTO reading_review
                       (device_id, candidate_val, raw_text, confidence, digit_confs, reason, status)
                       VALUES (%s,%s,%s,%s,%s,%s,'held') RETURNING review_id""",
                    (device_id, cand, text[:20], conf_pct, confs_json, verdict.note))
        review_id = cur.fetchone()["review_id"]
        ri = _copy(show_src, f"{_dir}/review/{device_id}_{review_id}.jpg")
        ra = _copy(yolo_src, f"{_dir}/review/{device_id}_{review_id}_yolo.jpg")
        cur.execute("UPDATE reading_review SET image_path=%s, annotated_path=%s WHERE review_id=%s",
                    (ri, ra, review_id))
        _trim_reviews(cur, device_id)
        conn.commit()
        cur.close()
        conn.close()
        return {"saved": False, "status": "held", "note": verdict.note, "review_id": review_id,
                "display": f"{cand:08.3f}" if cand is not None else None, "flags": verdict.flags}
    except Exception as e:
        print(f"[DB Error] save_reading: {e}")
        return {"saved": False, "status": "error", "note": f"ฐานข้อมูลผิดพลาด: {e}"}


# ----------------------------------------------------------------- อ่านข้อมูลสำหรับหน้าเว็บ
_COLS = """reading_id, reading_val, raw_text, confidence, ocr_digits, image_path, annotated_path,
           digit_confs, frames_used, note, flags, corrected_from,
           to_char(recorded_at,'DD/MM/YYYY HH24:MI:SS') AS time_str,
           (recorded_at >= NOW() - INTERVAL '2 days') AS is_online"""


def _exists(path):
    p = (path or "").replace("\\", "/").lstrip("/")
    return ("/" + p) if p and os.path.exists(p) else ""


def _versioned(path):
    """เหมือน _exists แต่ต่อท้ายเวลาแก้ไขไฟล์ (?m=) ให้เบราว์เซอร์โหลดรูปใหม่เมื่อไฟล์ถูกวาดทับ"""
    u = _exists(path)
    if not u:
        return ""
    try:
        return f"{u}?m={int(os.path.getmtime(u.lstrip('/')))}"
    except OSError:
        return u


def _digits_of(r):
    try:
        data = json.loads(r.get("digit_confs") or "null")
        if data:
            return [{"d": x["d"], "c": x["c"]} for x in data]
    except (ValueError, KeyError, TypeError):
        pass
    s = f"{float(r['reading_val']):08.3f}".replace(".", "")
    return [{"d": ch, "c": None} for ch in s]


def _view(r, device_id, fallback_raw=False):
    if not r:
        return None
    image = _exists(r.get("image_path"))
    if not image and fallback_raw:
        image = _exists(f"{_dir}/{device_id}_raw.jpg")
    cf = r.get("corrected_from")
    return {
        "reading_id": r.get("reading_id"), "reading": float(r["reading_val"]), "time": r.get("time_str") or "-",
        "image": image, "annotated": _versioned(r.get("annotated_path")),
        "conf": float(r.get("confidence") or 0), "digits": _digits_of(r),
        "frames": r.get("frames_used"), "note": r.get("note") or "", "raw_text": r.get("raw_text") or "",
        "source": r.get("source"),
        "flags": [f for f in (r.get("flags") or "").split(",") if f],
        "corrected_from": None if cf is None else float(cf),
    }


def _load_pair(cur, device_id):
    cur.execute("""SELECT device_id, house_no, zone, ST_Y(geom) AS lat, ST_X(geom) AS lng, initial_reading,
                          battery_pct, battery_v, to_char(battery_at,'DD/MM/YYYY HH24:MI') AS battery_at
                   FROM meters WHERE device_id=%s""", (device_id,))
    m = cur.fetchone()
    if not m:
        return None, None, None, 0
    cur.execute(f"""SELECT {_COLS} FROM water_readings WHERE device_id=%s
                    ORDER BY recorded_at DESC, reading_id DESC LIMIT 1""", (device_id,))
    cur_r = cur.fetchone()
    ensure_baseline(cur, device_id)
    cur.execute(f"""SELECT b.reading_id, b.reading_val, b.image_path, b.annotated_path, b.confidence, b.digit_confs,
                           NULL::integer AS frames_used, NULL::text AS note, NULL::text AS raw_text, b.source,
                           w.flags, w.corrected_from,
                           to_char(b.recorded_at,'DD/MM/YYYY HH24:MI:SS') AS time_str
                    FROM meter_baseline b LEFT JOIN water_readings w ON w.reading_id = b.reading_id
                    WHERE b.device_id=%s AND b.period_start={MONTH_START}""", (device_id,))
    st_r = cur.fetchone() or cur_r
    cur.execute("SELECT COUNT(*) AS n FROM reading_review WHERE device_id=%s AND status='pending'", (device_id,))
    pending = int(cur.fetchone()["n"])
    return m, cur_r, st_r, pending


@router.get("/api/compare/{device_id}")
def compare(device_id: str, history: int = 20):
    try:
        price = _get_price()
        conn = _get_db()
        cur = conn.cursor()
        m, cur_r, st_r, pending = _load_pair(cur, device_id)
        if not m:
            cur.close()
            conn.close()
            return {"status": "error", "message": "ไม่พบมิเตอร์"}
        conn.commit()
        cur.execute(f"""SELECT {_COLS} FROM water_readings WHERE device_id=%s
                        ORDER BY recorded_at DESC, reading_id DESC LIMIT %s""", (device_id, min(max(history, 1), 100)))
        hist_rows = cur.fetchall()
        alert = usage_alerts(cur).get(device_id, {})
        cur.close()
        conn.close()

        base = _view(st_r, device_id)
        curr = _view(cur_r, device_id, fallback_raw=True)
        sv = base["reading"] if base else 0.0
        cv = curr["reading"] if curr else sv
        use = float(max(math.floor(cv + 1e-6) - math.floor(sv + 1e-6), 0))   # ค่าน้ำคิดจากเลขเต็ม ตัดทศนิยมทิ้ง
        same = bool(base and curr and base["reading_id"] == curr["reading_id"])
        return {
            "status": "success", "device_id": m["device_id"], "house_no": m["house_no"], "zone": m["zone"],
            "unit_price": price, "baseline": base, "current": curr, "same_reading": same,
            "usage_m3": use, "total_cost": round(use * price, 2), "pending_review": pending,
            "battery_pct": None if m.get("battery_pct") is None else round(float(m["battery_pct"])),
            "battery_v": None if m.get("battery_v") is None else round(float(m["battery_v"]), 2),
            "int_digits": rl.INT_DIGITS, "keep_decimals": rl.KEEP_DECIMALS,
            "alert": bool(alert.get("alert")), "alert_text": alert.get("alert_text", ""),
            "rate_day": alert.get("rate_day"), "base_day": alert.get("base_day"),
            "is_online": bool(cur_r["is_online"]) if cur_r else False,
            "history": [_view(r, device_id) for r in hist_rows],
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/admin/meter-detail/{device_id}")
def meter_detail(device_id: str):
    """คงรูปแบบเดิมให้ dashboard.html / resident.html ใช้ต่อได้ เพิ่มฟิลด์ภาพ YOLO จำนวนรอตรวจ และสถานะแก้ไข/น้ำพุ่ง"""
    try:
        price = _get_price()
        conn = _get_db()
        cur = conn.cursor()
        m, cur_r, st_r, pending = _load_pair(cur, device_id)
        if not m:
            cur.close()
            conn.close()
            return {"status": "error", "message": "Meter not found"}
        conn.commit()
        alert = usage_alerts(cur).get(device_id, {})
        cur.close()
        conn.close()

        base = _view(st_r, device_id)
        curr = _view(cur_r, device_id, fallback_raw=True)
        sv = base["reading"] if base else 0.0
        cv = curr["reading"] if curr else sv
        use = float(max(math.floor(cv + 1e-6) - math.floor(sv + 1e-6), 0))   # ค่าน้ำคิดจากเลขเต็ม ตัดทศนิยมทิ้ง
        return {
            "status": "success", "device_id": m["device_id"], "house_no": m["house_no"], "zone": m["zone"],
            "lat": m["lat"], "lng": m["lng"],
            "battery_pct": None if m.get("battery_pct") is None else round(float(m["battery_pct"])),
            "battery_v": None if m.get("battery_v") is None else round(float(m["battery_v"]), 2),
            "battery_at": m.get("battery_at"),
            "initial_reading": float(m["initial_reading"]) if m["initial_reading"] is not None else None,
            "start_reading_id": (base or {}).get("reading_id") or 0, "start_reading": sv,
            "start_time": (base or {}).get("time", "-"), "start_image": (base or {}).get("image", ""),
            "start_annotated": (base or {}).get("annotated", ""),
            "start_conf": (base or {}).get("conf", 0), "start_digits": len((base or {}).get("digits", [])),
            "start_source": (base or {}).get("source"),
            "start_corrected_from": (base or {}).get("corrected_from"),
            "current_reading_id": (curr or {}).get("reading_id") or 0, "current_reading": cv,
            "current_time": (curr or {}).get("time", "-"), "current_image": (curr or {}).get("image", ""),
            "current_annotated": (curr or {}).get("annotated", ""),
            "current_conf": (curr or {}).get("conf", 0), "current_digits": len((curr or {}).get("digits", [])),
            "current_text": (curr or {}).get("raw_text", "-"),
            "current_corrected_from": (curr or {}).get("corrected_from"),
            "current_flags": (curr or {}).get("flags", []), "current_note": (curr or {}).get("note", ""),
            "usage_m3": use, "unit_price": price, "total_cost": round(use * price, 2),
            "pending_review": pending,
            "alert": bool(alert.get("alert")), "alert_text": alert.get("alert_text", ""),
            "rate_day": alert.get("rate_day"), "base_day": alert.get("base_day"),
            "int_digits": rl.INT_DIGITS, "keep_decimals": rl.KEEP_DECIMALS,
            "is_online": bool(cur_r["is_online"]) if cur_r else False,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/admin/reading-log/{device_id}")
def reading_log(device_id: str, limit: int = 20):
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute(f"""SELECT {_COLS} FROM water_readings WHERE device_id=%s
                        ORDER BY recorded_at DESC, reading_id DESC LIMIT %s""", (device_id, min(limit, 100)))
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return [{"time": r["time_str"], "display": f"{float(r['reading_val']):08.3f}", "ocr_text": r["raw_text"],
                 "confidence": float(r["confidence"] or 0), "digits": r["ocr_digits"], "note": r["note"],
                 "image": _exists(r["image_path"]), "annotated": _exists(r["annotated_path"])} for r in rows]
    except Exception:
        return []


# ----------------------------------------------------------------- ตัวอย่างสอน AI
def _save_sample(cur, *, device_id, reading_id, review_id, kind, old_val, new_val, old_text, digit_confs, src_image, note):
    """เก็บภาพ + เลขที่ถูกต้องไว้ให้นักพัฒนา (ถาวร อยู่ใน uploads/training/) คืน correction_id"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"{device_id}_{reading_id or 'r' + str(review_id)}_{stamp}.jpg"
    saved = _copy(src_image, f"{_dir}/training/{name}")
    cur.execute("""INSERT INTO reading_corrections
                   (device_id, reading_id, review_id, kind, old_val, new_val, old_text, label_text,
                    digit_confs, image_path, note)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING correction_id""",
                (device_id, reading_id, review_id, kind, old_val, new_val, (old_text or "")[:20],
                 _label_text(new_val), digit_confs, saved, note))
    return cur.fetchone()["correction_id"]


# ----------------------------------------------------------------- คิวตรวจทาน
@router.get("/api/admin/review-queue")
def review_queue(device_id: Optional[str] = None, limit: int = 50):
    try:
        conn = _get_db()
        cur = conn.cursor()
        sql = """SELECT review_id, device_id, candidate_val, raw_text, confidence, digit_confs, image_path,
                        annotated_path, reason, to_char(created_at,'DD/MM/YYYY HH24:MI:SS') AS t
                 FROM reading_review WHERE status='pending' {w} ORDER BY created_at DESC LIMIT %s"""
        if device_id:
            cur.execute(sql.format(w="AND device_id=%s"), (device_id, min(limit, 200)))
        else:
            cur.execute(sql.format(w=""), (min(limit, 200),))
        rows = cur.fetchall()
        cur.close()
        conn.close()
        out = []
        for r in rows:
            try:
                digits = json.loads(r["digit_confs"]) if r["digit_confs"] else []
            except ValueError:
                digits = []
            out.append({"review_id": r["review_id"], "device_id": r["device_id"],
                        "candidate": float(r["candidate_val"]) if r["candidate_val"] is not None else None,
                        "raw_text": r["raw_text"], "conf": float(r["confidence"] or 0), "digits": digits,
                        "image": _exists(r["image_path"]), "annotated": _exists(r["annotated_path"]),
                        "reason": r["reason"], "time": r["t"]})
        return out
    except Exception:
        return []


class ResolveModel(BaseModel):
    action: str                    # approve | reject
    value: Optional[float] = None  # ค่าที่เจ้าหน้าที่อ่านเองจากภาพ (ไม่ใส่ = ใช้ค่าที่ระบบอ่านได้)
    force: bool = False            # ยืนยันแม้ค่าต่ำกว่าค่าก่อนหน้า (เช่น เปลี่ยนมิเตอร์)


def _newest_reading_id(cur, device_id):
    cur.execute("SELECT reading_id FROM water_readings WHERE device_id=%s "
                "ORDER BY recorded_at DESC, reading_id DESC LIMIT 1", (device_id,))
    r = cur.fetchone()
    return r["reading_id"] if r else None


@router.post("/api/admin/review/{review_id}/resolve")
def resolve_review(review_id: int, body: ResolveModel):
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("SELECT * FROM reading_review WHERE review_id=%s AND status='pending'", (review_id,))
        rv = cur.fetchone()
        if not rv:
            cur.close()
            conn.close()
            return {"status": "error", "message": "ไม่พบรายการ หรือถูกจัดการไปแล้ว"}

        if body.action == "reject":
            cur.execute("UPDATE reading_review SET status='rejected', resolved_at=NOW(), image_path=NULL, "
                        "annotated_path=NULL WHERE review_id=%s", (review_id,))
            conn.commit()
            cur.close()
            conn.close()
            _delete_files(rv["image_path"], rv["annotated_path"])
            return {"status": "success", "message": "ทิ้งรายการแล้ว"}
        if body.action != "approve":
            cur.close()
            conn.close()
            return {"status": "error", "message": "action ต้องเป็น approve หรือ reject"}

        val = body.value if body.value is not None else (
            float(rv["candidate_val"]) if rv["candidate_val"] is not None else None)
        if val is None or not (0 <= val < 10000):
            cur.close()
            conn.close()
            return {"status": "error", "message": "ต้องระบุค่ามิเตอร์ 0000.000 - 9999.999"}
        val = _trunc(val)

        cur.execute("""SELECT reading_val FROM water_readings WHERE device_id=%s AND recorded_at <= %s
                       ORDER BY recorded_at DESC, reading_id DESC LIMIT 1""", (rv["device_id"], rv["created_at"]))
        prev = cur.fetchone()
        if prev and val < float(prev["reading_val"]) - rl.BACKWARD_TOL_M3 and not body.force:
            cur.close()
            conn.close()
            return {"status": "error", "need_force": True,
                    "message": f"ค่า {val:.3f} ต่ำกว่าค่าก่อนหน้า {float(prev['reading_val']):.3f} "
                               f"ยืนยันต่อหรือไม่ (เช่น เปลี่ยนมิเตอร์)"}

        edited = rv["candidate_val"] is None or abs(val - float(rv["candidate_val"])) > 0.0005
        note = ("เจ้าหน้าที่แก้ค่า" if edited else "เจ้าหน้าที่ยืนยัน") + f" (เดิม: {rv['reason'] or '-'})"
        cur.execute("""INSERT INTO water_readings
                       (device_id, reading_val, raw_text, confidence, angle_used, image_path, ocr_digits,
                        digit_confs, annotated_path, frames_used, note, recorded_at, flags)
                       VALUES (%s,%s,%s,%s,0,NULL,%s,%s,NULL,NULL,%s,%s,%s) RETURNING reading_id""",
                    (rv["device_id"], val, (rv["raw_text"] or "")[:20], rv["confidence"],
                     rl.N_DIGITS, rv["digit_confs"], note[:500], rv["created_at"], "reviewed"))
        new_id = cur.fetchone()["reading_id"]

        # ภาพ: ถ้าค่านี้กลายเป็นค่าล่าสุด ให้เป็นภาพ current (เขียนทับ) ไม่เช่นนั้นไม่เก็บภาพของแถวนี้
        if _newest_reading_id(cur, rv["device_id"]) == new_id:
            ci, ca = _cur_paths(rv["device_id"])
            img, ann = _copy(rv["image_path"], ci), _copy(rv["annotated_path"], ca)
            cur.execute("UPDATE water_readings SET image_path=%s, annotated_path=%s WHERE reading_id=%s",
                        (img, ann, new_id))
            cur.execute("UPDATE water_readings SET image_path=NULL, annotated_path=NULL "
                        "WHERE device_id=%s AND reading_id<>%s AND image_path=%s", (rv["device_id"], new_id, ci))

        # ภาพที่ AI ไม่แน่ใจ/อ่านผิด + เลขที่คนยืนยัน = ตัวอย่างสอนที่ดีที่สุด เก็บไว้ถาวร
        _save_sample(cur, device_id=rv["device_id"], reading_id=new_id, review_id=review_id,
                     kind="corrected" if edited else "confirmed",
                     old_val=rv["candidate_val"], new_val=val, old_text=rv["raw_text"],
                     digit_confs=rv["digit_confs"], src_image=rv["image_path"], note=rv["reason"])

        cur.execute("""UPDATE reading_review SET status='approved', resolved_at=NOW(), resolved_val=%s,
                       image_path=NULL, annotated_path=NULL WHERE review_id=%s""", (val, review_id))
        # ค่าที่เพิ่งยืนยันเก่ากว่าต้นเดือนที่เคยตั้งจากค่าแรกของเดือน -> คำนวณต้นเดือนใหม่
        cur.execute(f"""DELETE FROM meter_baseline WHERE device_id=%s AND period_start={MONTH_START}
                        AND source='first_of_month' AND recorded_at > %s""", (rv["device_id"], rv["created_at"]))
        ensure_baseline(cur, rv["device_id"])
        # ค่านี้เป็นต้นเดือนใหม่ แต่แถวของมันไม่มีภาพ -> ใช้ภาพรอตรวจเป็นภาพต้นเดือน
        cur.execute(f"""SELECT reading_id, image_path FROM meter_baseline
                        WHERE device_id=%s AND period_start={MONTH_START}""", (rv["device_id"],))
        b = cur.fetchone()
        if b and b["reading_id"] == new_id and not b["image_path"]:
            bi, ba = _base_paths(rv["device_id"])
            cur.execute(f"""UPDATE meter_baseline SET image_path=%s, annotated_path=%s
                            WHERE device_id=%s AND period_start={MONTH_START}""",
                        (_copy(rv["image_path"], bi), _copy(rv["annotated_path"], ba), rv["device_id"]))
        conn.commit()
        cur.close()
        conn.close()
        _delete_files(rv["image_path"], rv["annotated_path"])
        return {"status": "success", "message": f"บันทึกค่า {val:.3f} แล้ว"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ----------------------------------------------------------------- แอดมินแก้ค่าที่อ่านผิด
class CorrectModel(BaseModel):
    value: float
    note: Optional[str] = None
    force: bool = False   # ยืนยันแม้ค่านี้ขัดกับค่าข้างเคียง (เช่น เปลี่ยนมิเตอร์)


def _redraw_annotation(src, label_text, targets) -> bool:
    """วาดภาพ "ที่ AI ใช้อ่าน" ใหม่หลังแอดมินแก้ค่า: ใช้ตำแหน่งกรอบที่ตรวจจับได้จากภาพจริง แต่ใส่เลขที่แอดมินแก้
    กรอบสีน้ำเงิน = เลขที่แอดมินกำหนด  กรอบสีเทา = หลักท้ายที่ไม่ได้ระบุ (ใช้ที่ AI อ่าน)
    ตรวจจับไม่ครบ 7 หลัก -> แปะแถบ "ADMIN ..." บนภาพเดิมแทน  คืน True เมื่อเขียนภาพได้"""
    targets = [t for t in dict.fromkeys(targets) if t and os.path.isfile(t)]
    if not targets or not src or not os.path.isfile(src):
        return False
    try:
        import cv2
        import yolo_engine as ye
        fr = ye.read_frame(src, "_redraw")
        boxes = sorted(fr["boxes"], key=lambda d: d["x"]) if fr else []
        if fr and len(boxes) == rl.N_DIGITS:
            img = fr["rot_color"].copy()
            for i, b in enumerate(boxes):
                x1, y1, x2, y2 = [int(v) for v in b["box"]]
                fixed = i < len(label_text)
                ch = label_text[i] if fixed else b["digit"]
                color = (200, 120, 0) if fixed else (150, 150, 150)          # BGR: น้ำเงิน / เทา
                cv2.rectangle(img, (x1, y1), (x2, y2), color, 2)
                cv2.putText(img, ch, (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2, cv2.LINE_AA)
            out = ye._crop_zoom(img, boxes, pad_y=26)
        else:
            out = cv2.imread(targets[0])
            if out is None:
                return False
            txt = f"ADMIN {label_text[:rl.INT_DIGITS]}.{label_text[rl.INT_DIGITS:]}" if rl.KEEP_DECIMALS else f"ADMIN {label_text}"
            cv2.rectangle(out, (0, 0), (min(out.shape[1], 230), 28), (200, 120, 0), -1)
            cv2.putText(out, txt, (6, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2, cv2.LINE_AA)
        if out is None:
            return False
        for t in targets:
            cv2.imwrite(t, out)
        return True
    except Exception as e:
        print(f"[WARN] redraw annotation: {e}")
        return False


@router.post("/api/admin/reading/{reading_id}/correct")
def correct_reading(reading_id: int, body: CorrectModel):
    """แอดมินพิมพ์เลขที่ถูกต้องแทนค่าที่ AI อ่านผิด
    - แก้ค่าใน water_readings (และต้นเดือนถ้าเป็นค่าเดียวกัน) ยอดน้ำ/ค่าน้ำคำนวณใหม่ทันที
    - เก็บภาพ + เลขที่ถูกต้องไว้ถาวรใน uploads/training/ ให้นักพัฒนาสอน AI ต่อ"""
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("SELECT * FROM water_readings WHERE reading_id=%s", (reading_id,))
        row = cur.fetchone()
        if not row:
            cur.close()
            conn.close()
            return {"status": "error", "message": "ไม่พบค่าที่ต้องการแก้"}
        if not (0 <= body.value < 10000):
            cur.close()
            conn.close()
            return {"status": "error", "message": "ค่ามิเตอร์ต้องอยู่ระหว่าง 0000 - 9999.9"}
        val = _trunc(body.value)
        old = float(row["reading_val"])
        if abs(val - old) < 1e-6:
            cur.close()
            conn.close()
            return {"status": "error", "message": f"ค่านี้ตรงกับที่ระบบอ่านอยู่แล้ว ({old:.{max(rl.KEEP_DECIMALS, 1)}f})"}

        dev = row["device_id"]
        key = (row["recorded_at"], reading_id)
        cur.execute("""SELECT reading_val FROM water_readings WHERE device_id=%s AND (recorded_at, reading_id) < (%s, %s)
                       ORDER BY recorded_at DESC, reading_id DESC LIMIT 1""", (dev, *key))
        before = cur.fetchone()
        cur.execute("""SELECT reading_val FROM water_readings WHERE device_id=%s AND (recorded_at, reading_id) > (%s, %s)
                       ORDER BY recorded_at ASC, reading_id ASC LIMIT 1""", (dev, *key))
        after = cur.fetchone()
        tol = max(rl.BACKWARD_TOL_M3, 10.0 ** (-rl.KEEP_DECIMALS))
        if not body.force:
            if before and val < float(before["reading_val"]) - tol:
                cur.close()
                conn.close()
                return {"status": "error", "need_force": True,
                        "message": f"ค่า {val:g} ต่ำกว่าค่าก่อนหน้า {float(before['reading_val']):g} "
                                   f"ยืนยันแก้ต่อหรือไม่ (เช่น เปลี่ยนมิเตอร์)"}
            if after and val > float(after["reading_val"]) + tol:
                cur.close()
                conn.close()
                return {"status": "error", "need_force": True,
                        "message": f"ค่า {val:g} สูงกว่าค่าถัดไป {float(after['reading_val']):g} "
                                   f"ยืนยันแก้ต่อหรือไม่"}

        # ภาพของค่านี้: ภาพ current ถ้ายังเป็นของค่านี้ หรือภาพต้นเดือนถ้าค่านี้คือต้นเดือน
        src = row["image_path"] if _exists(row["image_path"]) else None
        if not src:
            cur.execute("SELECT image_path FROM meter_baseline WHERE device_id=%s AND reading_id=%s "
                        "ORDER BY period_start DESC LIMIT 1", (dev, reading_id))
            b = cur.fetchone()
            src = b["image_path"] if b and _exists(b["image_path"]) else None

        cid = _save_sample(cur, device_id=dev, reading_id=reading_id, review_id=None, kind="corrected",
                           old_val=old, new_val=val, old_text=row["raw_text"], digit_confs=row["digit_confs"],
                           src_image=src, note=(body.note or "").strip()[:300] or "แอดมินแก้ค่า")
        extra = f" · {body.note.strip()[:200]}" if body.note and body.note.strip() else ""
        cur.execute("""UPDATE water_readings
                       SET reading_val=%s, corrected_from=COALESCE(corrected_from, %s), corrected_at=NOW(),
                           note=%s, flags=%s
                       WHERE reading_id=%s""",
                    (val, old, f"แอดมินแก้ค่า (ระบบอ่านได้ {old:g}){extra}"[:500], "corrected", reading_id))
        cur.execute("UPDATE meter_baseline SET reading_val=%s WHERE device_id=%s AND reading_id=%s",
                    (val, dev, reading_id))
        cur.execute("SELECT annotated_path FROM meter_baseline WHERE device_id=%s AND reading_id=%s", (dev, reading_id))
        targets = [row["annotated_path"]] + [b["annotated_path"] for b in cur.fetchall()]
        conn.commit()
        cur.close()
        conn.close()
        # วาดภาพที่ AI ตรวจจับใหม่ให้ตรงกับเลขที่แก้ (นอกธุรกรรม เพราะต้องรันโมเดล)
        redrawn = _redraw_annotation(src, _label_text(val), [t for t in targets if t])
        return {"status": "success", "message": f"แก้ค่าเป็น {val:g} แล้ว", "device_id": dev, "old": old,
                "new": val, "correction_id": cid, "sample_saved": bool(src), "annotation_redrawn": redrawn}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ----------------------------------------------------------------- คำสั่งฝากถึงบอร์ด
# เว็บ -> เซิร์ฟเวอร์เก็บคำสั่งค้างไว้ที่มิเตอร์ -> บอร์ดตื่นมาส่งภาพ (/upload) ได้ฟิลด์ "command" ติดมากับคำตอบ
# คำสั่งส่งให้บอร์ดครั้งเดียว: ส่งซ้ำได้เฉพาะภายใน COMMAND_RETRY_SEC วินาทีหลังส่งครั้งแรก (กรณีบอร์ดส่งซ้ำเพราะรับคำตอบไม่ทัน)
# หลังจากนั้นการอัปโหลดครั้งถัดไปจะล้างคำสั่งทิ้งโดยไม่ส่งซ้ำ ไม่เช่นนั้นบอร์ดจะเปิด Wi-Fi ตั้งค่าซ้ำทุกรอบ
ALLOWED_COMMANDS = {"open_portal": "เปิด Wi-Fi ตั้งค่า"}
COMMAND_RETRY_SEC = int(os.getenv("COMMAND_RETRY_SEC", "300"))


def take_command(device_id) -> str:
    """เรียกหลังประมวลผลภาพของรอบนี้สำเร็จ คืนคำสั่งที่ต้องส่งให้บอร์ดในคำตอบ (ว่าง = ไม่มี)"""
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("""SELECT pending_command, command_sent_at,
                              EXTRACT(EPOCH FROM (NOW() - command_sent_at)) AS age
                       FROM meters WHERE device_id=%s FOR UPDATE""", (device_id,))
        r = cur.fetchone()
        cmd = ""
        if r and r["pending_command"]:
            known = r["pending_command"] in ALLOWED_COMMANDS
            if known and r["command_sent_at"] is None:
                cur.execute("UPDATE meters SET command_sent_at=NOW() WHERE device_id=%s", (device_id,))
                cmd = r["pending_command"]
            elif known and float(r["age"] or 0) <= COMMAND_RETRY_SEC:
                cmd = r["pending_command"]
            else:   # ส่งไปแล้วและพ้นช่วงส่งซ้ำ (หรือคำสั่งที่ไม่รู้จัก) -> ล้างทิ้ง
                cur.execute("UPDATE meters SET pending_command=NULL, command_at=NULL, command_sent_at=NULL "
                            "WHERE device_id=%s", (device_id,))
        conn.commit()
        cur.close()
        conn.close()
        return cmd
    except Exception as e:
        print(f"[DB Error] take_command: {e}")
        return ""


class CommandModel(BaseModel):
    command: str


@router.get("/api/admin/meter-command/{device_id}")
def get_meter_command(device_id: str):
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("""SELECT pending_command, to_char(command_at,'DD/MM/YYYY HH24:MI') AS requested,
                              command_sent_at IS NOT NULL AS delivered,
                              to_char(command_sent_at,'DD/MM/YYYY HH24:MI') AS delivered_at,
                              to_char(command_ack_at,'DD/MM/YYYY HH24:MI') AS acked_at
                       FROM meters WHERE device_id=%s""", (device_id,))
        m = cur.fetchone()
        if not m:
            cur.close()
            conn.close()
            return {"status": "error", "message": "ไม่พบมิเตอร์นี้"}
        cur.execute("""SELECT to_char(MAX(t),'DD/MM/YYYY HH24:MI') AS last_seen FROM (
                           SELECT MAX(recorded_at) AS t FROM water_readings WHERE device_id=%s
                           UNION ALL SELECT MAX(created_at) FROM reading_review WHERE device_id=%s) x""",
                    (device_id, device_id))
        seen = cur.fetchone()
        cur.close()
        conn.close()
        cmd = m["pending_command"]
        return {"status": "success", "pending": bool(cmd), "command": cmd or "",
                "label": ALLOWED_COMMANDS.get(cmd, cmd or ""), "requested_at": m["requested"],
                "delivered": bool(cmd) and bool(m["delivered"]), "delivered_at": m["delivered_at"],
                "acked_at": m.get("acked_at"),
                "last_seen": (seen or {}).get("last_seen")}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/admin/meter-command/{device_id}")
def set_meter_command(device_id: str, body: CommandModel):
    if body.command not in ALLOWED_COMMANDS:
        return {"status": "error", "message": "คำสั่งไม่ถูกต้อง"}
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("""UPDATE meters SET pending_command=%s, command_at=NOW(), command_sent_at=NULL, command_ack_at=NULL
                       WHERE device_id=%s RETURNING device_id""", (body.command, device_id))
        ok = cur.fetchone()
        conn.commit()
        cur.close()
        conn.close()
        if not ok:
            return {"status": "error", "message": "ไม่พบมิเตอร์นี้"}
        return {"status": "success", "message": f"ฝากคำสั่ง \"{ALLOWED_COMMANDS[body.command]}\" ไว้แล้ว บอร์ดจะรับเมื่อตื่นมาส่งภาพในรอบถัดไป"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/api/command-ack")
def command_ack(device_id: str = Form(...)):
    """บอร์ดเรียกหลังรับคำสั่ง (firmware v1.6) -> ล้างคำสั่งที่ส่งไปแล้วทิ้ง และจดเวลาที่บอร์ดรับไว้แสดงบน dashboard
    ล้างเฉพาะคำสั่งที่ถูกส่งแล้ว: ถ้าแอดมินฝากคำสั่งใหม่หลังจากนั้น (ยังไม่ถูกส่ง) จะไม่ถูกล้าง"""
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("""UPDATE meters SET pending_command=NULL, command_at=NULL, command_sent_at=NULL, command_ack_at=NOW()
                       WHERE device_id=%s AND command_sent_at IS NOT NULL""", (device_id,))
        conn.commit()
        cur.close()
        conn.close()
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.delete("/api/admin/meter-command/{device_id}")
def cancel_meter_command(device_id: str):
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("""UPDATE meters SET pending_command=NULL, command_at=NULL, command_sent_at=NULL
                       WHERE device_id=%s""", (device_id,))
        conn.commit()
        cur.close()
        conn.close()
        return {"status": "success", "message": "ยกเลิกคำสั่งที่ค้างอยู่แล้ว"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ----------------------------------------------------------------- ข้อมูลสำหรับนักพัฒนา (สอน AI)
@router.get("/api/dev/corrections/summary")
def corrections_summary():
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("""SELECT COUNT(*) AS total,
                              COUNT(*) FILTER (WHERE exported_at IS NULL AND image_path IS NOT NULL AND kind <> 'auto') AS fresh,
                              COUNT(*) FILTER (WHERE kind='auto') AS auto,
                              COUNT(*) FILTER (WHERE kind='corrected') AS corrected,
                              COUNT(*) FILTER (WHERE kind='confirmed') AS confirmed,
                              COUNT(*) FILTER (WHERE image_path IS NULL) AS no_image
                       FROM reading_corrections""")
        s = cur.fetchone()
        cur.close()
        conn.close()
        return {k: int(v or 0) for k, v in s.items()}
    except Exception as e:
        return {"error": str(e)}


@router.get("/api/dev/corrections")
def corrections_list(limit: int = 100):
    try:
        conn = _get_db()
        cur = conn.cursor()
        cur.execute("""SELECT correction_id, device_id, reading_id, kind, old_val, new_val, old_text, label_text, image_path,
                              note, to_char(created_at,'DD/MM/YYYY HH24:MI') AS t, exported_at IS NOT NULL AS exported
                       FROM reading_corrections ORDER BY created_at DESC, correction_id DESC LIMIT %s""",
                    (min(max(limit, 1), 500),))
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return [{**{k: (float(v) if k in ("old_val", "new_val") and v is not None else v) for k, v in r.items()},
                 "image": _exists(r["image_path"])} for r in rows]
    except Exception:
        return []


_ZIP_README = """ชุดข้อมูลสอน AI จากภาพที่แอดมินแก้ค่า/ยืนยันค่า (Smart WARI)

  images/       ภาพดิบจากกล้อง (ชื่อไฟล์ = <มิเตอร์>_<รหัสค่า>_<วันเวลา>.jpg)
  labels.csv    ชื่อไฟล์,เลขที่ถูกต้อง  (เลขเต็ม 4 หลัก + ทศนิยมที่ระบบเก็บ เช่น 40174)

ขั้นตอน (รันในโฟลเดอร์โปรเจกต์ที่มี build_training_set.py):
  python build_training_set.py images labels.csv dataset [data.yaml ของ Roboflow เดิม]
  yolo detect train model=best.pt data=dataset/data_merged.yaml epochs=50 imgsz=640 batch=8
แล้ววัดผลด้วย eval_accuracy.py กับภาพที่ไม่ได้ใช้สอนก่อนนำโมเดลใหม่ไปใช้จริง
"""


@router.get("/api/dev/corrections.zip")
def corrections_zip(mark: bool = False, include_exported: bool = False, include_auto: bool = False):
    """ดาวน์โหลดภาพ + ป้ายเลขที่แอดมินแก้ไว้ (ค่าเริ่มต้น: เฉพาะที่ยังไม่เคยส่งออก)  mark=true = ทำเครื่องหมายว่าส่งออกแล้ว"""
    conn = _get_db()
    cur = conn.cursor()
    cur.execute(f"""SELECT correction_id, device_id, kind, old_val, new_val, label_text, image_path
                    FROM reading_corrections WHERE image_path IS NOT NULL
                    {'' if include_exported else 'AND exported_at IS NULL'}
                    {'' if include_auto else "AND kind <> 'auto'"} ORDER BY correction_id""")
    rows = [r for r in cur.fetchall() if os.path.exists(r["image_path"])]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(["filename", "label", "device_id", "old_value", "new_value", "kind"])
        for r in rows:
            name = os.path.basename(r["image_path"])
            z.write(r["image_path"], f"images/{name}")
            w.writerow([name, r["label_text"], r["device_id"],
                        "" if r["old_val"] is None else f"{float(r['old_val']):g}", f"{float(r['new_val']):g}", r["kind"]])
        z.writestr("labels.csv", "﻿" + sio.getvalue())
        z.writestr("README.txt", _ZIP_README)
    if mark and rows:
        cur.execute("UPDATE reading_corrections SET exported_at=NOW() WHERE correction_id = ANY(%s)",
                    ([r["correction_id"] for r in rows],))
        conn.commit()
    cur.close()
    conn.close()
    fname = f"smartwari_training_{datetime.now().strftime('%Y%m%d_%H%M')}.zip"
    return Response(content=buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})