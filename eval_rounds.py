"""ส่วน "ทดสอบอุปกรณ์" (เฉพาะบัญชี dev): เก็บทุกรอบที่บอร์ดส่งภาพมา แล้วให้คนอ่านค่าจากภาพเทียบกับค่าที่ YOLO อ่าน

- แยกจากระบบหลัก: ตารางของตัวเอง (eval_rounds) ไฟล์ภาพของตัวเอง (uploads/eval/) ไม่แตะ water_readings
- เก็บรอบใหม่เฉพาะตอนเปิดสวิตช์ "เก็บผลทดสอบ" (system_settings: eval_capture = 1) ปิดแล้วระบบทำงานเหมือนเดิมทุกอย่าง
- ค่า YOLO และภาพกรอบ YOLO ไม่ถูกส่งให้หน้าเว็บจนกว่ารอบนั้นจะถูกกรอกค่าจากตาแล้ว (คนอ่านโดยไม่เห็นคำตอบของระบบ)
"""
import os
import re
import shutil
import time
from typing import Callable, Optional

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter()

_get_db: Callable = None
_is_dev: Callable = None
_dir = "uploads"
_eval_dir = "uploads/eval"
KEY = "eval_capture"

CONDITIONS = {"none": "น้ำไม่ไหล", "light": "ไหลเบา", "heavy": "ไหลแรง"}


def setup(get_db, upload_dir, is_dev_token):
    global _get_db, _is_dev, _dir, _eval_dir
    _get_db, _is_dev, _dir = get_db, is_dev_token, upload_dir
    _eval_dir = f"{upload_dir}/eval"
    os.makedirs(_eval_dir, exist_ok=True)
    conn = _get_db()
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS eval_rounds (
                       round_id SERIAL PRIMARY KEY,
                       device_id VARCHAR(50) NOT NULL,
                       created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                       image_path VARCHAR(255),
                       annotated_path VARCHAR(255),
                       yolo_text VARCHAR(20),
                       sys_status VARCHAR(20),
                       sys_display VARCHAR(20),
                       condition VARCHAR(10),
                       eye_text VARCHAR(20),
                       unreadable BOOLEAN DEFAULT FALSE,
                       is_match BOOLEAN,
                       labeled_at TIMESTAMP)""")
    conn.commit()
    cur.close()
    conn.close()


def _forbidden():
    return JSONResponse(status_code=403, content={
        "status": "error", "message": "เฉพาะบัญชี dev ที่ล็อกอินอยู่เท่านั้น (ล็อกอินใหม่ถ้าเพิ่งรีสตาร์ทเซิร์ฟเวอร์)"})


def _enabled(cur) -> bool:
    cur.execute("SELECT setting_val FROM system_settings WHERE setting_key=%s", (KEY,))
    r = cur.fetchone()
    return bool(r and r["setting_val"] == "1")


def _digits(s) -> str:
    return re.sub(r"\D", "", s or "")


def _copy(src, dst) -> Optional[str]:
    if not src or not os.path.isfile(src):
        return None
    shutil.copyfile(src, dst)
    return dst


# ----------------------------------------------------------------- เก็บรอบ (เรียกจาก /upload)
def capture(device_id: str, content: dict, raw_path: Optional[str] = None):
    """เรียกหลัง process_frames ในทุกรอบ ไม่ทำอะไรถ้าสวิตช์ปิด และห้ามทำให้การอัปโหลดล้มเหลว"""
    try:
        conn = _get_db()
        cur = conn.cursor()
        if not _enabled(cur):
            cur.close()
            conn.close()
            return
        result = content.get("result") or {}
        pv = result.get("previews") or {}
        stamp = f"{int(time.time() * 1000)}"
        base = f"{_eval_dir}/{device_id}_{stamp}"
        img = _copy(pv.get("rotated"), base + ".jpg") or _copy(raw_path, base + ".jpg")
        ann = _copy(pv.get("yolo"), base + "_yolo.jpg")
        cur.execute("""INSERT INTO eval_rounds (device_id, image_path, annotated_path, yolo_text, sys_status, sys_display)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (device_id, img, ann, _digits(result.get("final_text"))[:20],
                     str(content.get("result_status") or "")[:20], str(content.get("display") or "")[:20]))
        conn.commit()
        cur.close()
        conn.close()
        print(f"[EVAL] เก็บรอบทดสอบ {device_id} yolo={result.get('final_text')!r}")
    except Exception as e:
        print(f"[EVAL] เก็บรอบไม่สำเร็จ: {e}")


# ----------------------------------------------------------------- API
def _url(p):
    return f"/{p}" if p and os.path.isfile(p) else None


def _stats(cur) -> dict:
    cur.execute("""SELECT COUNT(*) AS total,
                          COUNT(*) FILTER (WHERE labeled_at IS NOT NULL) AS filled,
                          COUNT(*) FILTER (WHERE labeled_at IS NULL) AS pending,
                          COUNT(*) FILTER (WHERE unreadable) AS unreadable,
                          COUNT(*) FILTER (WHERE is_match IS TRUE) AS matched,
                          COUNT(*) FILTER (WHERE is_match IS FALSE) AS mismatched
                   FROM eval_rounds""")
    s = dict(cur.fetchone())
    cur.execute("""SELECT condition,
                          COUNT(*) FILTER (WHERE is_match IS NOT NULL) AS n,
                          COUNT(*) FILTER (WHERE is_match IS TRUE) AS ok
                   FROM eval_rounds WHERE labeled_at IS NOT NULL GROUP BY condition""")
    s["by_condition"] = {(r["condition"] or "-"): {"n": r["n"], "ok": r["ok"]} for r in cur.fetchall()}
    return s


@router.get("/api/admin/eval/state")
def eval_state(x_dev_token: Optional[str] = Header(None)):
    if not _is_dev(x_dev_token):
        return _forbidden()
    conn = _get_db()
    cur = conn.cursor()
    out = {"status": "success", "enabled": _enabled(cur), "conditions": CONDITIONS, **_stats(cur)}
    cur.close()
    conn.close()
    return out


class SwitchModel(BaseModel):
    on: bool


@router.post("/api/admin/eval/capture")
def eval_switch(data: SwitchModel, x_dev_token: Optional[str] = Header(None)):
    if not _is_dev(x_dev_token):
        return _forbidden()
    conn = _get_db()
    cur = conn.cursor()
    cur.execute("""INSERT INTO system_settings (setting_key, setting_val, description, updated_at)
                   VALUES (%s, %s, 'Capture rounds for device test', CURRENT_TIMESTAMP)
                   ON CONFLICT (setting_key) DO UPDATE
                   SET setting_val = EXCLUDED.setting_val, updated_at = CURRENT_TIMESTAMP""",
                (KEY, "1" if data.on else "0"))
    conn.commit()
    cur.close()
    conn.close()
    return {"status": "success", "enabled": data.on}


def _round_view(r, reveal: bool) -> dict:
    d = {"round_id": r["round_id"], "device_id": r["device_id"],
         "created_at": r["created_at"].strftime("%d/%m %H:%M:%S") if r["created_at"] else None,
         "image": _url(r["image_path"]), "condition": r["condition"],
         "filled": r["labeled_at"] is not None, "eye_text": r["eye_text"], "unreadable": r["unreadable"]}
    if reveal:
        d.update({"yolo_text": r["yolo_text"], "annotated": _url(r["annotated_path"]),
                  "is_match": r["is_match"], "sys_status": r["sys_status"]})
    return d


@router.get("/api/admin/eval/next")
def eval_next(x_dev_token: Optional[str] = Header(None)):
    """รอบที่ค้างอยู่ที่เก่าที่สุด (ไม่ส่งค่า YOLO)"""
    if not _is_dev(x_dev_token):
        return _forbidden()
    conn = _get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM eval_rounds WHERE labeled_at IS NULL ORDER BY round_id LIMIT 1")
    r = cur.fetchone()
    cur.execute("SELECT COUNT(*) AS n FROM eval_rounds")
    total = cur.fetchone()["n"]
    out = {"status": "success", "round": _round_view(r, False) if r else None, "total": total}
    if r:
        cur.execute("SELECT COUNT(*) AS n FROM eval_rounds WHERE round_id <= %s", (r["round_id"],))
        out["position"] = cur.fetchone()["n"]
    cur.close()
    conn.close()
    return out


@router.get("/api/admin/eval/round/{round_id}")
def eval_get(round_id: int, x_dev_token: Optional[str] = Header(None)):
    """เปิดรอบใดรอบหนึ่งเพื่อกรอก/แก้ ค่า YOLO จะถูกส่งเฉพาะรอบที่กรอกแล้ว"""
    if not _is_dev(x_dev_token):
        return _forbidden()
    conn = _get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM eval_rounds WHERE round_id=%s", (round_id,))
    r = cur.fetchone()
    cur.close()
    conn.close()
    if not r:
        return {"status": "error", "message": "ไม่พบรอบนี้"}
    return {"status": "success", "round": _round_view(r, r["labeled_at"] is not None)}


class LabelModel(BaseModel):
    eye_text: str = ""
    condition: str = "none"
    unreadable: bool = False


@router.post("/api/admin/eval/round/{round_id}/label")
def eval_label(round_id: int, data: LabelModel, x_dev_token: Optional[str] = Header(None)):
    if not _is_dev(x_dev_token):
        return _forbidden()
    if data.condition not in CONDITIONS:
        return {"status": "error", "message": "สภาวะไม่ถูกต้อง"}
    eye = _digits(data.eye_text)[:20]
    if not data.unreadable and not eye:
        return {"status": "error", "message": "กรอกตัวเลขที่อ่านได้ หรือกด \"อ่านไม่ออก\""}
    conn = _get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM eval_rounds WHERE round_id=%s", (round_id,))
    r = cur.fetchone()
    if not r:
        cur.close()
        conn.close()
        return {"status": "error", "message": "ไม่พบรอบนี้"}
    match = None if data.unreadable else (eye == (r["yolo_text"] or ""))
    cur.execute("""UPDATE eval_rounds SET eye_text=%s, unreadable=%s, condition=%s, is_match=%s, labeled_at=NOW()
                   WHERE round_id=%s""",
                (None if data.unreadable else eye, data.unreadable, data.condition, match, round_id))
    conn.commit()
    cur.execute("SELECT * FROM eval_rounds WHERE round_id=%s", (round_id,))
    r = cur.fetchone()
    cur.close()
    conn.close()
    return {"status": "success", "round": _round_view(r, True)}


@router.get("/api/admin/eval/rounds")
def eval_rounds(page: int = 1, size: int = 10, filter: str = "all", readable: int = 0,
                x_dev_token: Optional[str] = Header(None)):
    if not _is_dev(x_dev_token):
        return _forbidden()
    where = {"all": "TRUE", "pending": "labeled_at IS NULL", "filled": "labeled_at IS NOT NULL",
             "mismatch": "is_match IS FALSE", "match": "is_match IS TRUE"}.get(filter, "TRUE")
    if readable:   # แสดงเฉพาะรอบที่คนอ่านค่าได้ (ตัดรอบที่ยังไม่กรอกและรอบ "อ่านไม่ออก")
        where = f"({where}) AND labeled_at IS NOT NULL AND unreadable IS NOT TRUE"
    page, size = max(page, 1), min(max(size, 1), 100)
    conn = _get_db()
    cur = conn.cursor()
    cur.execute(f"SELECT COUNT(*) AS n FROM eval_rounds WHERE {where}")
    n = cur.fetchone()["n"]
    cur.execute(f"""SELECT *, ROW_NUMBER() OVER (ORDER BY round_id) AS seq FROM eval_rounds
                    WHERE {where} ORDER BY round_id DESC LIMIT %s OFFSET %s""", (size, (page - 1) * size))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    items = []
    for r in rows:
        v = _round_view(r, r["labeled_at"] is not None)
        v["seq"] = r["seq"]
        items.append(v)
    return {"status": "success", "items": items, "total": n, "page": page, "size": size}


@router.get("/api/admin/eval/export")
def eval_export(x_dev_token: Optional[str] = Header(None)):
    """ข้อมูลสำหรับส่งออก CSV/PDF: เฉพาะรอบที่กรอกแล้ว (ค่า YOLO เปิดเผยได้แล้ว) เรียงตามลำดับ ไม่มีวันเวลา"""
    if not _is_dev(x_dev_token):
        return _forbidden()
    conn = _get_db()
    cur = conn.cursor()
    cur.execute("""SELECT * FROM (SELECT *, ROW_NUMBER() OVER (ORDER BY round_id) AS seq FROM eval_rounds) t
                   WHERE labeled_at IS NOT NULL ORDER BY round_id""")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    items = [{"seq": r["seq"], "image": _url(r["image_path"]), "annotated": _url(r["annotated_path"]),
              "yolo_text": r["yolo_text"] or "", "eye_text": "" if r["unreadable"] else (r["eye_text"] or ""),
              "unreadable": bool(r["unreadable"])} for r in rows]
    return {"status": "success", "items": items}


class ResetModel(BaseModel):
    confirm: str = ""


@router.post("/api/admin/eval/reset")
def eval_reset(data: ResetModel, x_dev_token: Optional[str] = Header(None)):
    """ล้างทุกรอบทดสอบ (ตาราง + ไฟล์ภาพ) เพื่อเริ่มชุดใหม่ ต้องส่ง confirm = "RESET" """
    if not _is_dev(x_dev_token):
        return _forbidden()
    if data.confirm != "RESET":
        return {"status": "error", "message": "ไม่ได้ยืนยัน"}
    conn = _get_db()
    cur = conn.cursor()
    cur.execute("SELECT image_path, annotated_path FROM eval_rounds")
    paths = [p for r in cur.fetchall() for p in (r["image_path"], r["annotated_path"]) if p]
    cur.execute("TRUNCATE eval_rounds RESTART IDENTITY")
    conn.commit()
    cur.close()
    conn.close()
    removed = 0
    for p in paths:
        try:
            os.remove(p)
            removed += 1
        except OSError:
            pass
    return {"status": "success", "removed_files": removed}
