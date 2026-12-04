"""ทดสอบ main.py + reading_utils.py กับ PostgreSQL จริง (YOLO ถูกแทนด้วยตัวปลอมที่คืนค่าตามสคริปต์)

เตรียม:  psql -d water_meter_db -f tests/schema_stub.sql      (ใช้กับ DB ทดสอบเท่านั้น! ลบตารางจริงทิ้ง)
รัน:     python tests/integration_test.py
"""
import os
import sys
import tempfile
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
WORK = tempfile.mkdtemp()
os.chdir(WORK)
os.makedirs("templates")

os.environ.setdefault("METER_KEEP_DECIMALS", "3")
import reading_logic as rl  # noqa: E402

queue = []


def fake_extract(paths, device_id=None):
    text, conf = queue.pop(0)
    paths = [paths] if isinstance(paths, str) else list(paths)
    vote = rl.vote_digits([[{"digit": c, "conf": conf} for c in text]] * len(paths))
    os.makedirs("uploads/previews", exist_ok=True)
    pv = {}
    for k in ("rotated", "yolo", "ocr"):
        p = f"uploads/previews/{device_id}_{k}.jpg"
        open(p, "wb").write(b"\xff\xd8fake")
        pv[k] = p
    return {"reading": 0.0, "final_text": text, "selected_angle": 0, "yolo_conf": round(conf * 100, 1),
            "ocr_result": "-", "ocr_conf": 0.0, "ocr_head_mismatch": None, "verification_status": "yolo_vote",
            "vote": vote, "digit_count": len(text), "frames_total": len(paths),
            "frames_valid": vote.get("valid_frames", 0), "previews": pv, "raw_path": paths[0],
            "hint_value": rl.digits_to_value(text) if len(text) == 7 else None}


mod = types.ModuleType("yolo_engine")
mod.extract_meter_reading = fake_extract
sys.modules["yolo_engine"] = mod

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

c = TestClient(main.app)
DEV = "meter_t1"

# ล้างข้อมูลของอุปกรณ์ทดสอบจากรอบก่อน เพื่อให้รันซ้ำได้ (ตารางถูกสร้างตอน import main แล้ว)
_conn = main.get_db()
_cur = _conn.cursor()
for _t in ("reading_corrections", "reading_review", "meter_baseline", "water_readings", "meters", "users"):
    _cur.execute(f"DELETE FROM {_t} WHERE device_id=%s", (DEV,))
_cur.execute("DELETE FROM system_settings WHERE setting_key LIKE 'tier_%%' OR setting_key LIKE 'spike_%%'")
_conn.commit()
_cur.close()
_conn.close()


def up(text, conf=0.9, **extra):
    queue.append((text, conf))
    files = [("file", (f"f{i}.jpg", b"\xff\xd8x", "image/jpeg")) for i in range(3)]
    r = c.post("/upload", data={"device_id": DEV, **extra}, files=files)
    assert r.status_code == 200, r.text
    return r.json()


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


a = up("4032039", initial_reading="4017.088", lat="16.7462", lng="100.1996")
check(a["saved"] is False and a["result_status"] == "review", f"ภาพแรกที่ต่างจากค่าเริ่มต้น -> รอตรวจ ({a['note'][:60]})")
review1 = a["review_id"]

b = up("4017090")
check(b["saved"] is True and b["display"] == "4017.090", "ภาพแรกที่ตรงค่าเริ่มต้น -> บันทึก")

d = up("4012035")
check(d["saved"] is False, "ค่าลดลง -> รอตรวจ")
review2 = d["review_id"]

e = up("4017095")
check(e["saved"] is True, "ค่าถัดไปที่สมเหตุสมผล -> บันทึก")

j = c.get(f"/api/compare/{DEV}").json()
check(j["status"] == "success", "compare ตอบสำเร็จ")
check(j["int_digits"] == 4 and j["keep_decimals"] == 3, "compare บอกจำนวนทศนิยมที่ใช้")
check(abs(j["baseline"]["reading"] - 4017.090) < 1e-9 and abs(j["current"]["reading"] - 4017.095) < 1e-9,
      "ต้นเดือน=4017.090 ปัจจุบัน=4017.095")
check(abs(j["usage_m3"] - 0.0) < 1e-9, f"ใช้น้ำ 0 m³ (ตัดทศนิยม) (ได้ {j['usage_m3']})")
check(j["pending_review"] == 2, "มี 2 รายการรอตรวจ")
check(j["baseline"]["image"] == f"/uploads/baseline/{DEV}.jpg", "ภาพต้นเดือนเป็นไฟล์คงที่ใน baseline/")
check(j["current"]["image"] == f"/uploads/current/{DEV}.jpg", "ภาพปัจจุบันเป็นไฟล์คงที่ใน current/")
check(len(j["current"]["digits"]) == 7 and j["current"]["digits"][0]["c"] is not None, "มีความมั่นใจรายหลัก")

q = c.get(f"/api/admin/review-queue?device_id={DEV}").json()
check(len(q) == 2 and q[0]["reason"], "คิวตรวจทานแสดงเหตุผล")

r = c.post(f"/api/admin/review/{review1}/resolve", json={"action": "approve", "value": 4017.088}).json()
check(r["status"] == "success", f"เจ้าหน้าที่ยืนยันค่า 4017.088 ({r.get('message')})")
r = c.post(f"/api/admin/review/{review2}/resolve", json={"action": "reject"}).json()
check(r["status"] == "success", "ทิ้งรายการที่สอง")
r = c.post(f"/api/admin/review/{review2}/resolve", json={"action": "reject"}).json()
check(r["status"] == "error", "จัดการซ้ำไม่ได้")

j = c.get(f"/api/compare/{DEV}").json()
check(abs(j["baseline"]["reading"] - 4017.088) < 1e-9 and j["baseline"]["source"] == "first_of_month",
      "หลังยืนยัน ต้นเดือนเลื่อนไปเป็นภาพที่เก่ากว่า (4017.088)")
check(abs(j["usage_m3"] - 0.0) < 1e-9 and j["pending_review"] == 0, "ใช้น้ำ 0 (ตัดทศนิยม) และไม่เหลือรายการรอตรวจ")

rows = c.get("/api/admin/project-summary-table").json()
row = [x for x in rows if x["device_id"] == DEV][0]
check(abs(row["start_reading"] - 4017.088) < 1e-9 and abs(row["usage_m3"] - 0.0) < 1e-9,
      "ตารางสรุปโครงการใช้ต้นเดือนจาก meter_baseline")
gj = c.get("/api/meters-geojson").json()
check(any(abs(f["properties"]["usage"] - 0.0) < 1e-9 for f in gj["features"]), "แผนที่ GeoJSON ใช้ยอดเดียวกัน")

det = c.get(f"/api/admin/meter-detail/{DEV}").json()
check(det["status"] == "success" and abs(det["usage_m3"] - 0.0) < 1e-9 and "start_annotated" in det,
      "meter-detail (dashboard/resident เดิม) ยังใช้ได้")

# ข้ามเดือน: ต้นเดือน = ค่าสุดท้ายของเดือนก่อน
conn = main.get_db()
cur = conn.cursor()
cur.execute("""INSERT INTO water_readings (device_id, reading_val, raw_text, confidence, image_path, recorded_at)
               VALUES (%s, 4016.900, '4016900', 90, 'uploads/history/x.jpg',
                       date_trunc('month', CURRENT_DATE) - INTERVAL '1 hour')""", (DEV,))
cur.execute("DELETE FROM meter_baseline WHERE device_id=%s", (DEV,))
conn.commit()
cur.close()
conn.close()
j = c.get(f"/api/compare/{DEV}").json()
check(j["baseline"]["source"] == "prev_month_last" and abs(j["baseline"]["reading"] - 4016.900) < 1e-9,
      "ข้ามเดือน: ต้นเดือนใช้ค่าสุดท้ายของเดือนก่อน")
check(j["baseline"]["image"] == "", "ภาพต้นเดือนที่ไฟล์หาย -> ไม่เอาภาพปัจจุบันมาแทน")

# ---- ลงทะเบียนอัตโนมัติ: โซน + แบตเตอรี่ + บัญชีลูกบ้าน ----
r = c.post("/api/register-meter", data={"device_id": DEV, "zone": " b2 ", "lat": "16.75", "lng": "100.2", "battery_pct": "76", "battery_v": "3.95"}).json()
check(r["status"] == "success" and r["zone"] == "B2" and r["default_password"] == "123456", "register-meter ตอบสำเร็จ โซนถูกทำความสะอาด")
cx = main.get_db(); cc = cx.cursor()
cc.execute("SELECT username, password_hash, role FROM users WHERE device_id=%s", (DEV,))
us = cc.fetchall()
check(len(us) == 1 and us[0]["username"] == DEV and us[0]["password_hash"] == "123456" and us[0]["role"] == "resident", "สร้างบัญชีลูกบ้านอัตโนมัติ (user=Meter ID, รหัส 123456)")
cc.execute("UPDATE users SET password_hash='mine' WHERE device_id=%s", (DEV,)); cx.commit()
c.post("/api/register-meter", data={"device_id": DEV})
cc.execute("SELECT password_hash FROM users WHERE device_id=%s", (DEV,)); us = cc.fetchall()
check(len(us) == 1 and us[0]["password_hash"] == "mine", "ลงทะเบียนซ้ำ ไม่สร้างบัญชีซ้ำ ไม่ทับรหัสที่ลูกบ้านเปลี่ยน")
cc.close(); cx.close()
lg = c.post("/api/login", json={"username": DEV, "password": "mine"}).json()
check(lg["status"] == "success" and lg["role"] == "resident", "ลูกบ้านล็อกอินได้")
j = c.get(f"/api/compare/{DEV}").json()
check(j["zone"] == "B2" and j["battery_pct"] == 76 and abs(j["battery_v"] - 3.95) < 1e-9, "compare ส่งโซนและแบตเตอรี่")
up("4017090", zone="C", battery_pct="55")
j = c.get(f"/api/admin/meter-detail/{DEV}").json()
check(j["zone"] == "C" and j["battery_pct"] == 55 and abs(j["battery_v"] - 3.95) < 1e-9, "upload อัปเดตโซน/แบต (battery_v เดิมไม่หาย)")
row = [x for x in c.get("/api/admin/project-summary-table").json() if x["device_id"] == DEV][0]
check(row["battery_pct"] == 55 and row["zone"] == "C", "ตารางสรุปมีแบตเตอรี่")
gj = [f for f in c.get("/api/meters-geojson").json()["features"] if f["properties"]["id"] == DEV][0]
check(gj["properties"]["battery_pct"] == 55, "GeoJSON มีแบตเตอรี่")

# ---- เขียนทับรูป: ถ่ายซ้ำหลายรอบ จำนวนไฟล์ต้องไม่เพิ่ม ----
def count_files():
    return sum(len(f) for _, _, f in os.walk("uploads") if True)
for k in range(3):
    up(f"401709{k}")
n1 = count_files()
for k in range(5):
    up(f"40171{k}0")
check(count_files() == n1, f"ถ่ายเพิ่ม 5 รอบ จำนวนไฟล์ไม่เพิ่ม ({n1} ไฟล์)")
check(not os.path.exists("uploads/history"), "ไม่มีโฟลเดอร์ history แล้ว")
for k in range(9):   # รอตรวจเกินเพดาน -> ลบรูปเก่า
    up("1000000")
check(len([f for f in os.listdir("uploads/review") if f.endswith("_yolo.jpg") is False]) <= main.ru.REVIEW_KEEP,
      f"รูปรอตรวจเก็บไม่เกิน {main.ru.REVIEW_KEEP} ต่อมิเตอร์")

# ---- แอดมินแก้ค่า ----
j = c.get(f"/api/compare/{DEV}").json()
rid = j["current"]["reading_id"]
old = j["current"]["reading"]
r = c.post(f"/api/admin/reading/{rid}/correct", json={"value": old}).json()
check(r["status"] == "error", "แก้เป็นค่าเดิม -> ปฏิเสธ")
r = c.post(f"/api/admin/reading/{rid}/correct", json={"value": 10}).json()
check(r.get("need_force") is True, "ค่าต่ำกว่าค่าก่อนหน้ามาก -> ขอยืนยัน")
new = round(old + 0.234, 3)
r = c.post(f"/api/admin/reading/{rid}/correct", json={"value": new, "note": "หลักที่ 5 อ่านผิด"}).json()
check(r["status"] == "success" and r["sample_saved"] is True, f"แก้ค่าสำเร็จและเก็บภาพสอน AI ({r.get('message')})")
j = c.get(f"/api/compare/{DEV}").json()
check(abs(j["current"]["reading"] - new) < 1e-9 and j["current"]["corrected_from"] is not None,
      f"ค่าปัจจุบันถูกแก้ = {j['current']['reading']}")
sm = c.get("/api/dev/corrections/summary").json()
check(sm["total"] >= 1 and sm["fresh"] >= 1, f"สรุปชุดสอน AI: {sm}")
z = c.get("/api/dev/corrections.zip")
import io, zipfile
zf = zipfile.ZipFile(io.BytesIO(z.content))
names = zf.namelist()
check("labels.csv" in names and any(n.startswith("images/") for n in names), f"zip มีภาพ+labels ({names[:3]})")
lab = zf.read("labels.csv").decode("utf-8-sig").splitlines()
check(len(lab) >= 2 and len(lab[1].split(",")[1]) == 7, f"ป้ายเลขสอน AI = 4+ทศนิยมที่ใช้ (ทดสอบใช้ 3) ({lab[1]})")
z = c.get("/api/dev/corrections.zip?mark=true")
sm = c.get("/api/dev/corrections/summary").json()
check(sm["fresh"] == 0, "ทำเครื่องหมายส่งออกแล้ว")

# ---- เกณฑ์ระดับ + น้ำพุ่ง ----
cfg = c.get("/api/admin/alert-settings").json()
check(cfg["tier_critical_min"] == 80, "เกณฑ์เริ่มต้นอ่านได้")
bad = c.post("/api/admin/alert-settings", json={**cfg, "tier_normal_min": 90}).json()
check(bad["status"] == "error", "เกณฑ์ที่ไม่เรียงลำดับ -> ปฏิเสธ")
ok = c.post("/api/admin/alert-settings", json={**cfg, "tier_normal_min": 5, "tier_high_min": 10, "tier_critical_min": 20}).json()
check(ok["status"] == "success", "บันทึกเกณฑ์ใหม่")
conn = main.get_db(); cur = conn.cursor()
cur.execute("DELETE FROM water_readings WHERE device_id=%s", (DEV,))
cur.execute("DELETE FROM meter_baseline WHERE device_id=%s", (DEV,))
cur.execute("""INSERT INTO water_readings (device_id, reading_val, raw_text, confidence, recorded_at) VALUES
   (%s, 1000.0, '1', 90, NOW() - INTERVAL '5 days'), (%s, 1001.0, '1', 90, NOW() - INTERVAL '2 days'),
   (%s, 1002.0, '1', 90, NOW() - INTERVAL '1 day 1 hour'), (%s, 1012.0, '1', 90, NOW() - INTERVAL '1 hour')""",
   (DEV, DEV, DEV, DEV))
conn.commit(); cur.close(); conn.close()
row = [x for x in c.get("/api/admin/project-summary-table").json() if x["device_id"] == DEV][0]
check(row["alert"] is True and "m³/วัน" in row["alert_text"], f"ใช้พุ่ง 10 m³ ในวันเดียวจากปกติ ~0.3/วัน -> แจ้งเตือน ({row['alert_text']})")
check(row["tier"] in ("normal", "high", "critical"), f"ระดับตามเกณฑ์ใหม่: {row['status']}")
gj = [f for f in c.get("/api/meters-geojson").json()["features"] if f["properties"]["id"] == DEV][0]
check(gj["properties"]["alert"] is True, "GeoJSON ส่งธงน้ำพุ่ง")
c.post("/api/admin/alert-settings", json=cfg)
print("ALL INTEGRATION CHECKS PASSED")
