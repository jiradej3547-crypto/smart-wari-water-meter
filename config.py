"""ค่าตั้งค่าที่เป็นความลับ อ่านจากตัวแปรสภาพแวดล้อมหรือไฟล์ .env (ไม่ฝังในโค้ด)

ใช้งาน: คัดลอก .env.example เป็น .env แล้วแก้ค่า (ห้ามนำ .env ไปแชร์หรือใส่ในเล่ม)
"""
import os


def _load_dotenv(path: str) -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key.strip(), val)  # ตัวแปรที่ตั้งไว้ในระบบมีสิทธิ์เหนือกว่า .env


_load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "database": os.getenv("DB_NAME", "water_meter_db"),
    "user": os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", ""),
    "port": int(os.getenv("DB_PORT", "5432")),
}
if not DB_CONFIG["password"]:
    raise RuntimeError("ยังไม่ได้ตั้ง DB_PASSWORD: คัดลอก .env.example เป็น .env แล้วกรอกรหัสผ่านฐานข้อมูล")

# บัญชีนักพัฒนา และรหัสผ่านสำรองของผู้ดูแล: ถ้าไม่ตั้งค่า = ปิดใช้งานช่องทางนั้น
DEV_USERNAME = os.getenv("DEV_USERNAME", "")
DEV_PASSWORD = os.getenv("DEV_PASSWORD", "")
MASTER_OVERRIDE_PASS = os.getenv("MASTER_OVERRIDE_PASS", "")
