import hmac
import json
import secrets
import os
import shutil
import re
import time
from typing import List, Optional
from fastapi import FastAPI, File, Form, Header, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import psycopg2
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel
from yolo_engine import extract_meter_reading

import reading_logic as rl
import reading_utils as ru
import eval_rounds as ev

app = FastAPI(title="Smart WARI")

UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

# ======================= ค่าลับ/การเชื่อมต่อ PostgreSQL อ่านจาก .env (ดู config.py) =======================
from config import DB_CONFIG, DEV_PASSWORD, DEV_USERNAME, MASTER_OVERRIDE_PASS


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def get_db():
    return psycopg2.connect(**DB_CONFIG, cursor_factory=RealDictCursor)


BOARD_UPDATES_POSITION = os.getenv("BOARD_UPDATES_POSITION", "0") == "1"
DEFAULT_LNG, DEFAULT_LAT = 100.1996, 16.7462


def safe_device_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", raw or "")[:50]
    return cleaned or "meter_001"


def to_float(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def raw_image_path(device_id: str) -> str:
    return f"{UPLOAD_DIR}/{device_id}_raw.jpg"


DEFAULT_RESIDENT_PASSWORD = os.getenv("DEFAULT_RESIDENT_PASSWORD", "123456")


def clean_zone(raw) -> Optional[str]:
    """โซนจากบอร์ด: ตัดช่องว่าง ตัวพิมพ์ใหญ่ ยาวไม่เกิน 10 ตัวอักษร (ว่าง = ไม่เปลี่ยนโซนเดิม)"""
    z = re.sub(r"[^A-Za-z0-9ก-๙_-]", "", (raw or "").strip())[:10].upper()
    return z or None


def ensure_meter_exists(device_id: str, lat: Optional[float] = None, lng: Optional[float] = None,
                        initial_reading: Optional[float] = None, zone: Optional[str] = None):
    """สร้างมิเตอร์ใหม่ (พิกัด โซน ค่าเริ่มต้น) และสร้างบัญชีลูกบ้านให้อัตโนมัติ
    บัญชี: ชื่อผู้ใช้ = Meter ID, รหัสผ่านเริ่มต้น = DEFAULT_RESIDENT_PASSWORD (123456)"""
    use_lat = lat if lat is not None else DEFAULT_LAT
    use_lng = lng if lng is not None else DEFAULT_LNG
    zone = clean_zone(zone)
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO meters (device_id, house_no, zone, geom, initial_reading)
            VALUES (%s, %s, COALESCE(%s, 'A'), ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s)
            ON CONFLICT (device_id) DO UPDATE
            SET initial_reading = COALESCE(EXCLUDED.initial_reading, meters.initial_reading),
                zone = COALESCE(%s, meters.zone);
            """,
            (device_id, device_id, zone, use_lng, use_lat, initial_reading, zone),
        )
        # สร้างบัญชีลูกบ้านเฉพาะเมื่อยังไม่มี (ไม่เขียนทับรหัสที่ลูกบ้านเปลี่ยนเอง)
        cur.execute(
            """
            INSERT INTO users (username, password_hash, role, device_id)
            SELECT %s, %s, 'resident', %s
            WHERE NOT EXISTS (
                SELECT 1 FROM users WHERE username = %s OR (device_id = %s AND role = 'resident')
            )
            """,
            (device_id, DEFAULT_RESIDENT_PASSWORD, device_id, device_id, device_id),
        )
        if BOARD_UPDATES_POSITION and lat is not None and lng is not None:
            cur.execute(
                "UPDATE meters SET geom = ST_SetSRID(ST_MakePoint(%s, %s), 4326) WHERE device_id = %s",
                (use_lng, use_lat, device_id),
            )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"[DB Error] ensure meter: {e}")


def get_system_setting(key: str, default_val: str) -> str:
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS system_settings (
                setting_key VARCHAR(50) PRIMARY KEY,
                setting_val VARCHAR(100) NOT NULL,
                description TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        cur.execute(
            "SELECT setting_val FROM system_settings WHERE setting_key = %s",
            (key,),
        )
        row = cur.fetchone()
        if not row:
            cur.execute(
                """
                INSERT INTO system_settings (setting_key, setting_val, description)
                VALUES (%s, %s, 'System setting configuration')
                ON CONFLICT DO NOTHING;
                """,
                (key, default_val),
            )
            conn.commit()
            cur.close()
            conn.close()
            return default_val
        cur.close()
        conn.close()
        return row["setting_val"]
    except Exception:
        return default_val


def get_current_water_price() -> float:
    return float(get_system_setting("water_unit_price", "20.00"))


def get_billing_cutoff_day() -> int:
    return int(get_system_setting("billing_cutoff_day", "30"))


# ---------- โหมดการทำงานของบอร์ด (เลือกจากเว็บ เฉพาะบัญชี dev) ----------
DEVICE_MODE_KEY = "device_mode"
DEVICE_MODES = {
    "normal": "ใช้งานจริง 4 รอบ/วัน (06:00, 12:00, 18:00, 23:55)",
    "demo": "สาธิต (ถ่ายทุก 60 วินาที)",
}
DEVICE_SCHEDULE = ["06:00", "12:00", "18:00", "23:55"]


def get_device_mode() -> str:
    m = get_system_setting(DEVICE_MODE_KEY, "normal")
    return m if m in DEVICE_MODES else "normal"


# โทเคนล็อกอินของบัญชี dev เก็บในหน่วยความจำ (หายเมื่อรีสตาร์ทเซิร์ฟเวอร์ ต้องล็อกอินใหม่)
DEV_TOKEN_TTL_SEC = 12 * 3600
_dev_tokens: dict = {}


def issue_dev_token() -> str:
    now = time.time()
    for t in [t for t, exp in _dev_tokens.items() if exp < now]:
        _dev_tokens.pop(t, None)
    token = secrets.token_urlsafe(32)
    _dev_tokens[token] = now + DEV_TOKEN_TTL_SEC
    return token


def is_dev_token(token: Optional[str]) -> bool:
    exp = _dev_tokens.get(token or "")
    return bool(exp and exp >= time.time())


# ======================= Pydantic Models =======================


class LoginModel(BaseModel):
    username: str
    password: str


class ChangePasswordModel(BaseModel):
    username: str
    old_password: str
    new_password: str


class AdminResetPasswordModel(BaseModel):
    target_username: str
    new_password: str = "1234"


class SystemSettingModel(BaseModel):
    setting_key: str
    setting_val: str


class DeviceModeModel(BaseModel):
    mode: str


class DeleteMeterModel(BaseModel):
    device_id: str
    confirm_id: str                 # ต้องพิมพ์ Meter ID ซ้ำให้ตรง (กันลบพลาด)
    keep_training: bool = True      # เก็บภาพสอน AI (reading_corrections + uploads/training) ไว้


# ======================= Authentication & Settings APIs =======================


@app.post("/api/login")
def login(req: LoginModel):
    if DEV_USERNAME and DEV_PASSWORD and _same(req.username, DEV_USERNAME) and _same(req.password, DEV_PASSWORD):
        return {
            "status": "success",
            "role": "dev",
            "redirect": "/dashboard",
            "device_id": None,
            "token": issue_dev_token(),
        }

    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT u.user_id, u.username, u.password_hash, u.role, u.device_id, m.house_no
            FROM users u
            LEFT JOIN meters m ON u.device_id = m.device_id
            WHERE u.username = %s
        """,
            (req.username,),
        )
        user = cur.fetchone()
        cur.close()
        conn.close()

        if user:
            is_valid_password = user["password_hash"] == req.password
            is_master_bypass = bool(MASTER_OVERRIDE_PASS) and _same(req.password, MASTER_OVERRIDE_PASS)

            if is_valid_password or is_master_bypass:
                role = user["role"]
                if role == "admin":
                    target_url = "/dashboard"
                elif role == "dev":
                    target_url = "/dashboard"
                else:
                    dev_id = user["device_id"] or "meter_001"
                    target_url = f"/resident?device_id={dev_id}"

                result = {
                    "status": "success",
                    "role": role,
                    "redirect": target_url,
                    "device_id": user["device_id"],
                }
                if role == "dev":
                    result["token"] = issue_dev_token()
                return result

        return {
            "status": "error",
            "message": "ชื่อผู้ใช้งานหรือรหัสผ่านไม่ถูกต้อง",
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/api/change-password")
def change_password(data: ChangePasswordModel):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "SELECT password_hash FROM users WHERE username = %s",
            (data.username,),
        )
        user = cur.fetchone()

        if not user or user["password_hash"] != data.old_password:
            cur.close()
            conn.close()
            return {"status": "error", "message": "รหัสผ่านเดิมไม่ถูกต้อง"}

        cur.execute(
            "UPDATE users SET password_hash = %s WHERE username = %s",
            (data.new_password, data.username),
        )
        conn.commit()
        cur.close()
        conn.close()
        return {"status": "success", "message": "เปลี่ยนรหัสผ่านสำเร็จเรียบร้อย"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/api/admin/resident-passwords")
def get_resident_passwords():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            SELECT u.username AS house_no, u.password_hash, u.device_id, m.zone
            FROM users u
            LEFT JOIN meters m ON u.device_id = m.device_id
            WHERE u.role = 'resident'
            ORDER BY u.username ASC
        """)
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return rows
    except Exception:
        return []


@app.post("/api/admin/reset-password")
def admin_reset_password(data: AdminResetPasswordModel):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "UPDATE users SET password_hash = %s WHERE username = %s",
            (data.new_password, data.target_username),
        )
        conn.commit()
        cur.close()
        conn.close()
        return {
            "status": "success",
            "message": f"รีเซ็ตรหัสผ่านบ้าน {data.target_username} สำเร็จ",
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/api/system-settings")
def get_system_settings():
    return {
        "water_unit_price": get_current_water_price(),
        "billing_cutoff_day": get_billing_cutoff_day(),
        "alert": ru.alert_settings(),
    }


@app.post("/api/admin/update-system-setting")
def update_system_setting(data: SystemSettingModel):
    if data.setting_key == DEVICE_MODE_KEY:
        return {"status": "error", "message": "โหมดบอร์ดตั้งได้เฉพาะบัญชี dev ผ่านเมนูโหมดการทำงาน"}
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO system_settings (setting_key, setting_val, updated_at)
            VALUES (%s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (setting_key) DO UPDATE 
            SET setting_val = EXCLUDED.setting_val, updated_at = CURRENT_TIMESTAMP;
            """,
            (data.setting_key, data.setting_val),
        )
        conn.commit()
        cur.close()
        conn.close()
        return {"status": "success", "message": "บันทึกการตั้งค่าระบบสำเร็จ"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/api/device-mode")
def read_device_mode():
    mode = get_device_mode()
    return {"status": "success", "mode": mode, "label": DEVICE_MODES[mode],
            "schedule": DEVICE_SCHEDULE, "modes": DEVICE_MODES}


@app.post("/api/admin/alert-settings")
def save_alert_settings(data: ru.AlertSettingsModel, x_dev_token: Optional[str] = Header(None)):
    if not is_dev_token(x_dev_token):
        return JSONResponse(status_code=403, content={
            "status": "error", "message": "เฉพาะบัญชี dev ที่ล็อกอินอยู่เท่านั้น (ล็อกอินใหม่ถ้าเพิ่งรีสตาร์ทเซิร์ฟเวอร์)"})
    return ru.set_alert_settings(data)


@app.post("/api/admin/device-mode")
def set_device_mode(data: DeviceModeModel, x_dev_token: Optional[str] = Header(None)):
    if not is_dev_token(x_dev_token):
        return JSONResponse(status_code=403, content={
            "status": "error", "message": "เฉพาะบัญชี dev ที่ล็อกอินอยู่เท่านั้น (ล็อกอินใหม่ถ้าเพิ่งรีสตาร์ทเซิร์ฟเวอร์)"})
    if data.mode not in DEVICE_MODES:
        return {"status": "error", "message": "โหมดไม่ถูกต้อง"}
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO system_settings (setting_key, setting_val, description, updated_at)
            VALUES (%s, %s, 'Device operating mode', CURRENT_TIMESTAMP)
            ON CONFLICT (setting_key) DO UPDATE
            SET setting_val = EXCLUDED.setting_val, updated_at = CURRENT_TIMESTAMP;
            """,
            (DEVICE_MODE_KEY, data.mode),
        )
        conn.commit()
        cur.close()
        conn.close()
        return {"status": "success", "mode": data.mode,
                "message": f"ตั้งโหมด \"{DEVICE_MODES[data.mode]}\" แล้ว บอร์ดจะเปลี่ยนตามเมื่อส่งภาพรอบถัดไป"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _remove_upload_file(path) -> int:
    """ลบไฟล์เฉพาะที่อยู่ใต้ UPLOAD_DIR เท่านั้น (กัน path แปลก ๆ ในฐานข้อมูล) คืน 1 ถ้าลบได้"""
    if not path:
        return 0
    try:
        root = os.path.abspath(UPLOAD_DIR)
        full = os.path.abspath(path)
        if os.path.commonpath([root, full]) == root and os.path.isfile(full):
            os.remove(full)
            return 1
    except Exception as e:
        print(f"[Delete] ลบไฟล์ไม่ได้ {path}: {e}")
    return 0


@app.post("/api/admin/delete-meter")
def delete_meter(data: DeleteMeterModel, x_dev_token: Optional[str] = Header(None)):
    """ลบมิเตอร์ + บัญชีลูกบ้าน + ค่าอ่านทั้งหมด + ภาพ (เฉพาะบัญชี dev) กู้คืนไม่ได้"""
    if not is_dev_token(x_dev_token):
        return JSONResponse(status_code=403, content={
            "status": "error", "message": "เฉพาะบัญชี dev ที่ล็อกอินอยู่เท่านั้น (ล็อกอินใหม่ถ้าเพิ่งรีสตาร์ทเซิร์ฟเวอร์)"})
    dev = data.device_id
    if not dev or dev != safe_device_id(dev):
        return {"status": "error", "message": "Meter ID ไม่ถูกต้อง"}
    if data.confirm_id != dev:
        return {"status": "error", "message": "Meter ID ที่พิมพ์ยืนยันไม่ตรง จึงไม่ได้ลบ"}
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM meters WHERE device_id = %s", (dev,))
        if not cur.fetchone():
            cur.close()
            conn.close()
            return {"status": "error", "message": f"ไม่พบมิเตอร์ {dev}"}

        # รวบรวมพาธไฟล์จากฐานข้อมูลก่อนลบแถว (ไม่เดาจากชื่อไฟล์ เพราะ ID บางตัวเป็นคำนำหน้าของ ID อื่น)
        paths = set()
        for sql in (
            "SELECT image_path AS a, annotated_path AS b FROM water_readings WHERE device_id=%s",
            "SELECT image_path AS a, annotated_path AS b FROM meter_baseline WHERE device_id=%s",
            "SELECT image_path AS a, annotated_path AS b FROM reading_review WHERE device_id=%s",
        ):
            cur.execute(sql, (dev,))
            for r in cur.fetchall():
                paths.update([r["a"], r["b"]])
        if not data.keep_training:
            cur.execute("SELECT image_path AS a FROM reading_corrections WHERE device_id=%s", (dev,))
            paths.update(r["a"] for r in cur.fetchall())
        for rel in (f"{dev}_raw.jpg", *[f"{dev}_frame{i}.jpg" for i in range(5)]):
            paths.add(f"{UPLOAD_DIR}/{rel}")
        for sub in ("current", "baseline"):
            paths.add(f"{UPLOAD_DIR}/{sub}/{dev}.jpg")
            paths.add(f"{UPLOAD_DIR}/{sub}/{dev}_yolo.jpg")

        counts = {}
        cur.execute("DELETE FROM water_readings WHERE device_id=%s", (dev,))
        counts["readings"] = cur.rowcount
        cur.execute("DELETE FROM meter_baseline WHERE device_id=%s", (dev,))
        cur.execute("DELETE FROM reading_review WHERE device_id=%s", (dev,))
        if not data.keep_training:
            cur.execute("DELETE FROM reading_corrections WHERE device_id=%s", (dev,))
        # ลบเฉพาะบัญชีลูกบ้านของมิเตอร์นี้ ไม่แตะบัญชี admin/dev
        cur.execute("DELETE FROM users WHERE device_id=%s AND role='resident'", (dev,))
        counts["users"] = cur.rowcount
        cur.execute("DELETE FROM meters WHERE device_id=%s", (dev,))
        conn.commit()
        cur.close()
        conn.close()

        counts["files"] = sum(_remove_upload_file(p) for p in paths)
        print(f"[Delete] dev ลบมิเตอร์ {dev}: {counts}")
        return {"status": "success", "counts": counts,
                "message": f"ลบมิเตอร์ {dev} แล้ว (ค่าอ่าน {counts['readings']} รายการ, บัญชี {counts['users']}, ไฟล์ภาพ {counts['files']})"
                           + (" · เก็บภาพสอน AI ไว้" if data.keep_training else "")
                           + " · ถ้าบอร์ดยังเปิดอยู่ มันจะลงทะเบียนตัวเองใหม่ตอนส่งภาพรอบถัดไป ให้ปิดบอร์ดก่อน"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ======================= Project Summary & Analytics APIs =======================


@app.get("/api/admin/project-summary-table")
def get_project_summary_table():
    try:
        conn = get_db()
        cur = conn.cursor()
        unit_price = get_current_water_price()

        cur.execute(
            """
            SELECT
                m.device_id,
                m.house_no,
                m.zone, m.battery_pct, m.battery_v,
                COALESCE(b.reading_val, r_first.first_reading, r_latest.latest_reading, 0.0) AS start_reading,
                COALESCE(r_latest.latest_reading, 0.0) AS current_reading,
                GREATEST(FLOOR(COALESCE(r_latest.latest_reading, 0.0)::numeric + 0.000001) - FLOOR(COALESCE(b.reading_val, r_first.first_reading, r_latest.latest_reading, 0.0)::numeric + 0.000001), 0.0) AS usage_val,
                COALESCE(to_char(r_latest.last_time, 'DD/MM/YYYY HH24:MI'), '-') AS last_updated,
                COALESCE(r_latest.last_time >= NOW() - INTERVAL '2 days', false) AS is_online
            FROM meters m
            LEFT JOIN meter_baseline b ON b.device_id = m.device_id
                 AND b.period_start = date_trunc('month', CURRENT_DATE)::date
            LEFT JOIN LATERAL (
                SELECT reading_val AS latest_reading, recorded_at AS last_time
                FROM water_readings
                WHERE device_id = m.device_id
                ORDER BY recorded_at DESC, reading_id DESC
                LIMIT 1
            ) r_latest ON TRUE
            LEFT JOIN LATERAL (
                SELECT reading_val AS first_reading
                FROM water_readings
                WHERE device_id = m.device_id
                  AND date_trunc('month', recorded_at) = date_trunc('month', CURRENT_DATE)
                ORDER BY recorded_at ASC, reading_id ASC
                LIMIT 1
            ) r_first ON TRUE
            ORDER BY m.device_id ASC;
            """
        )
        rows = cur.fetchall()
        cur.close()
        conn.close()

        data = []
        st_cfg = ru.alert_settings()
        try:
            conn2 = get_db()
            cur2 = conn2.cursor()
            alerts = ru.usage_alerts(cur2, st_cfg)
            cur2.close()
            conn2.close()
        except Exception as e:
            print(f"[Alert] {e}")
            alerts = {}
        for r in rows:
            usage = float(r["usage_val"])
            tier = ru.tier_of(usage, st_cfg)
            status = ru.tier_text(tier, st_cfg)
            al = alerts.get(r["device_id"], {})
            data.append(
                {
                    "device_id": r["device_id"],
                    "house_no": r["house_no"],
                    "zone": r["zone"],
                    "start_reading": float(r["start_reading"]),
                    "current_reading": float(r["current_reading"]),
                    "usage_m3": usage,
                    "unit_price": unit_price,
                    "total_cost": round(usage * unit_price, 2),
                    "last_updated": r["last_updated"],
                    "is_online": bool(r["is_online"]),
                    "battery_pct": None if r["battery_pct"] is None else round(float(r["battery_pct"])),
                    "battery_v": None if r["battery_v"] is None else round(float(r["battery_v"]), 2),
                    "status": status,
                    "tier": tier,
                    "alert": bool(al.get("alert")),
                    "alert_text": al.get("alert_text", ""),
                    "rate_day": al.get("rate_day"),
                }
            )
        return data
    except Exception as e:
        print(f"[DB Error] summary table: {e}")
        return []


@app.get("/api/admin/analytics-chart")
def get_analytics_chart(
    scope: str = "project",
    target: str = "all",
    period: str = "24h",
    zone: str = "all",
):
    unit_price = get_current_water_price()
    labels = []
    usage_data = []
    billable_data = []

    try:
        conn = get_db()
        cur = conn.cursor()

        where_clauses = ["w.reading_val < 10000"]
        params = []
        if scope == "single" and target != "all":
            where_clauses.append("w.device_id = %s")
            params.append(target)
        elif zone != "all":
            where_clauses.append("m.zone = %s")
            params.append(zone)
        filter_sql = " AND ".join(where_clauses)

        # ใช้ "ค่าสูงสุดสะสม" (running max) ของเลขมิเตอร์ แทนค่าดิบ
        # มิเตอร์จริงเลขไม่ถอยหลัง ถ้ามีเฟรมอ่านพลาดต่ำกว่าเดิม (เช่น 4017.1 -> 4012.4 -> 4017.7)
        # จะไม่ถูกนับเป็นน้ำที่ไหลเพิ่มตอนที่ค่ากลับมาปกติ ทำให้กราฟตรงกับตารางสรุป
        deltas_cte = f"""
            base AS (
                SELECT w.device_id, w.recorded_at, w.reading_id,
                       MAX(w.reading_val) OVER (
                           PARTITION BY w.device_id ORDER BY w.recorded_at, w.reading_id
                       ) AS cm
                FROM water_readings w
                JOIN meters m ON w.device_id = m.device_id
                WHERE {filter_sql}
            ),
            deltas AS (
                SELECT recorded_at,
                       GREATEST(cm - LAG(cm) OVER (
                           PARTITION BY device_id ORDER BY recorded_at, reading_id
                       ), 0.0) AS delta,
                       -- ค่าน้ำคิดจากเลขจำนวนเต็ม 4 หลักเท่านั้น (ตรงกับตารางสรุป)
                       GREATEST(FLOOR(cm) - LAG(FLOOR(cm)) OVER (
                           PARTITION BY device_id ORDER BY recorded_at, reading_id
                       ), 0.0) AS bdelta
                FROM base
            )
        """

        if period == "24h":
            query = f"""
                WITH slots AS (SELECT generate_series(0, 23) AS hr),
                {deltas_cte},
                agg AS (
                    SELECT EXTRACT(HOUR FROM recorded_at)::int AS hr, SUM(delta) AS val, SUM(bdelta) AS bval
                    FROM deltas
                    WHERE recorded_at::date = CURRENT_DATE
                    GROUP BY 1
                )
                SELECT LPAD(s.hr::text, 2, '0') || ':00' AS lbl, COALESCE(a.val, 0.0) AS val, COALESCE(a.bval, 0.0) AS bval
                FROM slots s LEFT JOIN agg a ON a.hr = s.hr
                ORDER BY s.hr ASC;
            """
        elif period == "weekly":
            query = f"""
                WITH week_series AS (
                    SELECT generate_series(
                        date_trunc('week', CURRENT_DATE),
                        date_trunc('week', CURRENT_DATE) + INTERVAL '6 days',
                        INTERVAL '1 day'
                    )::date AS day_dt
                ),
                {deltas_cte},
                agg AS (
                    SELECT recorded_at::date AS day_dt, SUM(delta) AS val, SUM(bdelta) AS bval
                    FROM deltas
                    WHERE recorded_at::date >= date_trunc('week', CURRENT_DATE)::date
                      AND recorded_at::date <= (date_trunc('week', CURRENT_DATE) + INTERVAL '6 days')::date
                    GROUP BY 1
                )
                SELECT CASE EXTRACT(ISODOW FROM w.day_dt)::int
                            WHEN 1 THEN 'จันทร์' WHEN 2 THEN 'อังคาร' WHEN 3 THEN 'พุธ'
                            WHEN 4 THEN 'พฤหัสฯ' WHEN 5 THEN 'ศุกร์' WHEN 6 THEN 'เสาร์'
                            WHEN 7 THEN 'อาทิตย์'
                       END AS lbl,
                       COALESCE(a.val, 0.0) AS val, COALESCE(a.bval, 0.0) AS bval
                FROM week_series w LEFT JOIN agg a ON a.day_dt = w.day_dt
                ORDER BY w.day_dt ASC;
            """
        elif period == "monthly":
            query = f"""
                WITH month_series AS (
                    SELECT generate_series(
                        date_trunc('month', CURRENT_DATE)::date,
                        (date_trunc('month', CURRENT_DATE) + INTERVAL '1 month - 1 day')::date,
                        INTERVAL '1 day'
                    )::date AS day_dt
                ),
                {deltas_cte},
                agg AS (
                    SELECT recorded_at::date AS day_dt, SUM(delta) AS val, SUM(bdelta) AS bval
                    FROM deltas
                    WHERE date_trunc('month', recorded_at) = date_trunc('month', CURRENT_DATE)
                    GROUP BY 1
                )
                SELECT 'วันที่ ' || EXTRACT(DAY FROM s.day_dt)::int AS lbl, COALESCE(a.val, 0.0) AS val, COALESCE(a.bval, 0.0) AS bval
                FROM month_series s LEFT JOIN agg a ON a.day_dt = s.day_dt
                ORDER BY s.day_dt ASC;
            """
        else:  # yearly
            query = f"""
                WITH month_series AS (SELECT generate_series(1, 12) AS m_num),
                {deltas_cte},
                agg AS (
                    SELECT EXTRACT(MONTH FROM recorded_at)::int AS m_num, SUM(delta) AS val, SUM(bdelta) AS bval
                    FROM deltas
                    WHERE EXTRACT(YEAR FROM recorded_at) = EXTRACT(YEAR FROM CURRENT_DATE)
                    GROUP BY 1
                )
                SELECT CASE s.m_num
                            WHEN 1 THEN 'ม.ค.' WHEN 2 THEN 'ก.พ.' WHEN 3 THEN 'มี.ค.'
                            WHEN 4 THEN 'เม.ย.' WHEN 5 THEN 'พ.ค.' WHEN 6 THEN 'มิ.ย.'
                            WHEN 7 THEN 'ก.ค.' WHEN 8 THEN 'ส.ค.' WHEN 9 THEN 'ก.ย.'
                            WHEN 10 THEN 'ต.ค.' WHEN 11 THEN 'พ.ย.' WHEN 12 THEN 'ธ.ค.'
                       END AS lbl,
                       COALESCE(a.val, 0.0) AS val, COALESCE(a.bval, 0.0) AS bval
                FROM month_series s LEFT JOIN agg a ON a.m_num = s.m_num
                ORDER BY s.m_num ASC;
            """

        cur.execute(query, tuple(params))
        rows = cur.fetchall()
        labels = [r["lbl"] for r in rows]
        usage_data = [round(float(r["val"]), 3) for r in rows]
        billable_data = [float(r["bval"]) for r in rows]
        cur.close()
        conn.close()
    except Exception as e:
        print(f"[DB Error] analytics chart: {e}")
        labels = []
        usage_data = []
        billable_data = []

    cost_data = [round(u * unit_price, 2) for u in billable_data]
    return {
        "labels": labels,
        "usage": usage_data,
        "cost": cost_data,
        "unit_price": unit_price,
    }


# ======================= General APIs =======================


@app.get("/api/meter-list")
def get_meter_list():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "SELECT device_id, house_no, zone FROM meters ORDER BY device_id ASC"
        )
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return rows
    except Exception:
        return []


def process_frames(device_id, frame_paths, lat=None, lng=None, initial=None):
    """อ่านค่าจากเฟรมในรอบเดียวกัน -> โหวตทีละหลัก -> ตรวจ -> บันทึก (หรือส่งเข้าคิวตรวจทาน)"""
    result = extract_meter_reading(frame_paths, device_id)
    raw_path = raw_image_path(device_id)
    best = result.get("raw_path") or frame_paths[0]
    if os.path.abspath(best) != os.path.abspath(raw_path):
        shutil.copyfile(best, raw_path)
    saved = ru.save_reading(device_id, result, raw_path, lat, lng, initial)
    print(
        f"[UPLOAD] {device_id}: text={result.get('final_text')} "
        f"frames={result.get('frames_valid')}/{result.get('frames_total')} "
        f"status={saved.get('status')} saved={saved['saved']} ({saved['note']})"
    )

    t = int(time.time() * 1000)
    pv = result.get("previews") or {}

    def url(p):
        return f"/{p}?t={t}" if p else ""

    return {
        "status": "success",
        "device_id": device_id,
        "saved": saved["saved"],
        "result_status": saved.get("status"),
        "note": saved["note"],
        "display": saved.get("display"),
        "review_id": saved.get("review_id"),
        "raw_url": url(pv.get("rotated")) or f"/uploads/{device_id}_raw.jpg?t={t}",
        "rotated_url": url(pv.get("rotated")),
        "yolo_url": url(pv.get("yolo")),
        "crop_url": url(pv.get("crop")),
        "result": result,
    }


def store_battery(device_id: str, battery_pct, battery_v):
    """บันทึกระดับแบตเตอรี่ล่าสุดที่บอร์ดรายงาน (ไม่ส่งมา = ไม่แตะค่าเดิม)"""
    pct, volt = to_float(battery_pct), to_float(battery_v)
    if pct is None and volt is None:
        return
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """UPDATE meters SET battery_pct = COALESCE(%s, battery_pct),
                                 battery_v = COALESCE(%s, battery_v),
                                 battery_at = NOW()
               WHERE device_id = %s""",
            (None if pct is None else max(0.0, min(pct, 100.0)), volt, device_id),
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"[DB Error] battery: {e}")


@app.post("/api/register-meter")
def register_meter(
    device_id: str = Form(...),
    zone: Optional[str] = Form(None),
    lat: Optional[str] = Form(None),
    lng: Optional[str] = Form(None),
    initial_reading: Optional[str] = Form(None),
    battery_pct: Optional[str] = Form(None),
    battery_v: Optional[str] = Form(None),
):
    """บอร์ดเรียกครั้งแรกหลังตั้งค่า: สร้างมิเตอร์ + บัญชีลูกบ้าน (รหัสเริ่มต้น 123456) ทันที"""
    device_id = safe_device_id(device_id)
    ensure_meter_exists(device_id, to_float(lat), to_float(lng), to_float(initial_reading), zone)
    store_battery(device_id, battery_pct, battery_v)
    print(f"[REGISTER] {device_id} zone={clean_zone(zone)} lat={lat} lng={lng}")
    return {"status": "success", "device_id": device_id, "zone": clean_zone(zone) or "A",
            "username": device_id, "default_password": DEFAULT_RESIDENT_PASSWORD}


@app.post("/upload")
def upload_meter_image(
    device_id: str = Form("meter_001"),
    lat: Optional[str] = Form(None),
    lng: Optional[str] = Form(None),
    initial_reading: Optional[str] = Form(None),
    zone: Optional[str] = Form(None),
    battery_pct: Optional[str] = Form(None),
    battery_v: Optional[str] = Form(None),
    file: List[UploadFile] = File(...),
):
    """รับภาพ 1-5 เฟรมในรอบเดียวกัน (ESP32-CAM ส่ง 3 เฟรม) แล้วโหวตทีละหลัก"""
    device_id = safe_device_id(device_id)
    ensure_meter_exists(device_id, to_float(lat), to_float(lng), to_float(initial_reading), zone)
    store_battery(device_id, battery_pct, battery_v)
    frame_paths = []
    for i, f in enumerate(file[:5]):
        p = f"{UPLOAD_DIR}/{device_id}_frame{i}.jpg"
        with open(p, "wb") as buffer:
            shutil.copyfileobj(f.file, buffer)
        frame_paths.append(p)

    content = process_frames(
        device_id, frame_paths, to_float(lat), to_float(lng), to_float(initial_reading)
    )
    # คำสั่งที่แอดมินฝากไว้ (เช่น open_portal) ต้องอยู่ติดกับ "saved" ต้นเนื้อหา เพราะ firmware อ่านคำตอบแค่ ~1500 ไบต์แรก
    ev.capture(device_id, content, raw_image_path(device_id))   # เก็บรอบไว้ทดสอบ (ทำงานเฉพาะตอนเปิดสวิตช์)
    command = ru.take_command(device_id)
    mode = get_device_mode()
    ordered = {}
    for k, v in content.items():
        ordered[k] = v
        if k == "saved":
            ordered["mode"] = mode
            ordered["command"] = command
    ordered.setdefault("mode", mode)
    ordered.setdefault("command", command)
    return JSONResponse(content=ordered, status_code=200)


@app.get("/api/meter-latest")
def get_latest_data(device_id: str = "meter_001"):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT reading_val as reading, raw_text as final_text, confidence, 
                   to_char(recorded_at, 'HH24:MI:SS') as timestamp
            FROM water_readings 
            WHERE device_id = %s 
            ORDER BY recorded_at DESC, reading_id DESC
            LIMIT 1
            """,
            (device_id,),
        )
        row = cur.fetchone()
        cur.close()
        conn.close()
        if row:
            return {
                "device_id": device_id,
                "reading": float(row["reading"]),
                "final_text": row["final_text"],
                "meter_type": "Standard",
                "confidence": float(row["confidence"]),
                "timestamp": row["timestamp"],
            }
    except Exception as e:
        print(f"[DB Error]: {e}")

    return {
        "device_id": device_id,
        "reading": 0.0,
        "final_text": "-",
        "meter_type": "รอข้อมูล",
        "confidence": 0.0,
        "timestamp": "--:--:--",
    }


@app.get("/api/meters-geojson")
def get_meters_geojson():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT m.device_id, m.house_no, m.zone, m.battery_pct,
                   COALESCE(r.reading_val, 0.0) AS reading,
                   GREATEST(FLOOR(COALESCE(r.reading_val, 0.0)::numeric + 0.000001) - FLOOR(COALESCE(b.reading_val, f.reading_val, r.reading_val, 0.0)::numeric + 0.000001), 0.0) AS usage_val,
                   COALESCE(r.recorded_at >= NOW() - INTERVAL '2 days', false) AS is_online,
                   ST_AsGeoJSON(m.geom) AS geojson
            FROM meters m
            LEFT JOIN meter_baseline b ON b.device_id = m.device_id
                 AND b.period_start = date_trunc('month', CURRENT_DATE)::date
            LEFT JOIN LATERAL (
                SELECT reading_val, recorded_at
                FROM water_readings
                WHERE device_id = m.device_id
                ORDER BY recorded_at DESC, reading_id DESC
                LIMIT 1
            ) r ON true
            LEFT JOIN LATERAL (
                SELECT reading_val
                FROM water_readings
                WHERE device_id = m.device_id
                  AND date_trunc('month', recorded_at) = date_trunc('month', CURRENT_DATE)
                ORDER BY recorded_at ASC, reading_id ASC
                LIMIT 1
            ) f ON true
            """
        )
        rows = cur.fetchall()
        st_cfg = ru.alert_settings()
        alerts = ru.usage_alerts(cur, st_cfg)
        cur.close()
        conn.close()

        features = []
        for r in rows:
            if r["geojson"]:
                features.append(
                    {
                        "type": "Feature",
                        "geometry": json.loads(r["geojson"]),
                        "properties": {
                            "id": r["device_id"],
                            "house": r["house_no"],
                            "zone": r["zone"],
                            "reading": float(r["reading"]),
                            "usage": float(r["usage_val"]),
                            "tier": ru.tier_of(r["usage_val"], st_cfg),
                            "alert": bool(alerts.get(r["device_id"], {}).get("alert")),
                            "is_online": bool(r["is_online"]),
                            "battery_pct": None if r["battery_pct"] is None else round(float(r["battery_pct"])),
                        },
                    }
                )
        return {"type": "FeatureCollection", "features": features}
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/pipelines-geojson")
def get_pipelines_geojson():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "SELECT pipe_id, pipe_name, pipe_type, ST_AsGeoJSON(geom) as geojson FROM pipelines"
        )
        rows = cur.fetchall()
        cur.close()
        conn.close()

        features = []
        for r in rows:
            if r["geojson"]:
                features.append(
                    {
                        "type": "Feature",
                        "geometry": json.loads(r["geojson"]),
                        "properties": {
                            "pipe_id": r["pipe_id"],
                            "pipe_name": r["pipe_name"],
                            "pipe_type": r["pipe_type"],
                        },
                    }
                )
        return {"type": "FeatureCollection", "features": features}
    except Exception as e:
        return {"error": str(e)}


# ======================= Page Routings =======================


@app.get("/", response_class=FileResponse)
def serve_login_page():
    return FileResponse("templates/login.html")


@app.get("/dashboard", response_class=FileResponse)
def serve_dashboard():
    return FileResponse("templates/dashboard.html")


@app.get("/resident", response_class=FileResponse)
def serve_resident():
    return FileResponse("templates/resident.html")


ru.setup(get_db, get_current_water_price, UPLOAD_DIR, ensure_meter_exists)


def ensure_battery_columns():
    try:
        conn = get_db()
        cur = conn.cursor()
        for sql in (
            "ALTER TABLE meters ADD COLUMN IF NOT EXISTS battery_pct REAL",
            "ALTER TABLE meters ADD COLUMN IF NOT EXISTS battery_v REAL",
            "ALTER TABLE meters ADD COLUMN IF NOT EXISTS battery_at TIMESTAMP",
        ):
            cur.execute(sql)
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"[DB Error] battery columns: {e}")


ensure_battery_columns()
ev.setup(get_db, UPLOAD_DIR, is_dev_token)
app.include_router(ru.router)
app.include_router(ev.router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)