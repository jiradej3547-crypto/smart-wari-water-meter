# Smart WARI

ระบบอ่านค่ามาตรวัดน้ำอัตโนมัติด้วยกล้อง IoT: **ESP32-CAM** ถ่ายภาพหน้าปัดมาตรวัดแอนะล็อก → เซิร์ฟเวอร์ **FastAPI + YOLOv8** อ่านตัวเลขทีละหลัก → เก็บใน **PostgreSQL/PostGIS** → แสดงบน **เว็บแผนที่** (Leaflet 2 มิติ / MapLibre GL 3 มิติ)


## ภาพรวมการทำงาน

1. อุปกรณ์ (ESP32-CAM ในกล่องครอบทึบแสง ใช้แบตเตอรี่ 18650 + โซลาร์) ตื่นจาก Deep Sleep วันละ 4 รอบ (06:00, 12:00, 18:00 และ 23:55 น.) ถ่ายภาพ 3 ภาพ แล้วส่งไปที่ `POST /upload` พร้อมแรงดันแบตเตอรี่
2. เซิร์ฟเวอร์เตรียมภาพ (CLAHE, หมุนหามุมที่ตัวเลขตั้งตรง) → YOLOv8 ตรวจจับตัวเลขแต่ละหลัก → โหวตทีละหลักข้ามภาพ
3. ตรวจความสมเหตุสมผลของค่า (ห้ามลดลง, เพิ่มได้ไม่เกินอัตราไหลที่กำหนด) → ผ่านให้บันทึก ไม่ผ่านให้เข้าคิวตรวจทาน (`reading_review`) เพื่อให้ผู้ดูแลยืนยัน
4. เว็บแสดงมาตรวัดบนแผนที่ ปริมาณน้ำ ค่าน้ำ (`U = R₂ − R₁`, `C = U × P`) และแจ้งเตือนการใช้น้ำผิดปกติ

## โครงสร้างโฟลเดอร์

| ไฟล์ / โฟลเดอร์ | หน้าที่ |
|---|---|
| `main.py` | แอป FastAPI: รับภาพ (`/upload`), API ข้อมูลมาตรวัด/ท่อ (GeoJSON), เข้าสู่ระบบ, หน้าเว็บ `/`, `/dashboard`, `/resident` |
| `yolo_engine.py` | โหลดโมเดล YOLOv8 (`best.pt` หรือไฟล์จากตัวแปร `YOLO_MODEL`) อ่านตัวเลขทีละหลักและโหวตหลายเฟรม |
| `reading_logic.py` | ตรรกะตัดสินค่า: โหวต, ตรวจความสมเหตุสมผลตามเวลา, แฟลกน้ำพุ่งสูง (ไม่พึ่งฐานข้อมูล ทดสอบแยกได้) |
| `reading_utils.py` | บันทึกค่าที่ผ่านการตรวจ, ภาพต้นเดือน/ปัจจุบัน, คิวตรวจทาน, การแก้ค่าโดยผู้ดูแล, API หน้าเทียบภาพ |
| `config.py` | อ่านค่าตั้งค่าจากตัวแปรสภาพแวดล้อมหรือ `.env` |
| `database.py` | การเชื่อมต่อ PostgreSQL |
| `best.pt` | น้ำหนักโมเดล YOLOv8n (ฝึกจากชุดข้อมูล Water Meter Digit v3 บน Roboflow Universe) |
| `train_meter.py` | สคริปต์สั่งฝึกโมเดล YOLOv8n ด้วย Ultralytics (25 รอบ ขนาดภาพ 640 batch 8) ชี้ไปที่ `data.yaml` ในโฟลเดอร์ชุดข้อมูลที่ดาวน์โหลดจาก Roboflow (ไม่ได้รวมไว้ในที่นี้) |
| `templates/` | หน้าเว็บ: `login.html`, `dashboard.html` (ผู้ดูแล), `resident.html` (ผู้ใช้น้ำ) |
| `firmware/` | เฟิร์มแวร์ ESP32-CAM (Arduino) ถ่าย 3 เฟรมต่อรอบ — `Smart_WARI_Firmware_v1_6/Smart_WARI_Firmware_v1_6.ino` |
| `tests/` | ทดสอบ: `test_reading_logic.py` (ตรรกะ), `smoke_engine.py` (เส้นทางโค้ดของ yolo_engine ด้วย YOLO ปลอม), `integration_test.py` (ต้องมีฐานข้อมูลทดสอบ) |
| `tools/` | สคริปต์ช่วย เช่น `cleanup_old_images.py` |
| `eval_accuracy.py` | วัดความถูกต้องของการอ่านค่า เทียบกับค่าที่ผู้วิจัยอ่านด้วยสายตา (`labels.csv`) |
| `build_training_set.py` | สร้างชุดข้อมูลจากภาพที่ผู้ดูแลแก้ค่า สำหรับฝึกโมเดลเพิ่มในอนาคต (**ไม่ได้ใช้ในวิทยานิพนธ์**) |
| `fix_data.sql` | สคริปต์ SQL แก้ข้อมูลทดสอบเก่า (รันทีละส่วนใน pgAdmin) |
| `CHANGES.md` | บันทึกการเปลี่ยนแปลง |
| `3D/` | ไฟล์แบบกล่องครอบอุปกรณ์สำหรับพิมพ์ 3 มิติ (`.stl` และ `.3mf`) |
| `schema.sql` | สคริปต์สร้างตารางหลัก (`meters`, `water_readings`, `pipelines`, `users`) และเปิด PostGIS |
| `requirements.txt` | รายการไลบรารี Python |

## ติดตั้งและรัน (ร่าง)

1. ติดตั้ง Python 3.12, PostgreSQL และส่วนขยาย PostGIS
2. ติดตั้งไลบรารี: `pip install -r requirements.txt`
3. คัดลอก `.env.example` เป็น `.env` แล้วกรอกค่าฐานข้อมูลและรหัสผ่าน (**ห้ามอัป `.env` ขึ้น GitHub**)
4. สร้างฐานข้อมูล `water_meter_db` แล้วรัน `schema.sql` (ตารางหลัก 4 ตาราง) ส่วนตาราง `meter_baseline`, `reading_review`, `reading_corrections`, `system_settings` และ `eval_rounds` โปรแกรมสร้างให้เองเมื่อรัน
5. รันเซิร์ฟเวอร์: `python main.py` (พอร์ต 8000) หรือ `uvicorn main:app --host 0.0.0.0 --port 8000`
6. เฟิร์มแวร์: เปิดไฟล์ใน `firmware/` ด้วย Arduino IDE เลือกบอร์ด AI-Thinker ESP32-CAM (Arduino-ESP32 core 3.x, เปิด PSRAM) แล้วตั้ง Wi-Fi และที่อยู่เซิร์ฟเวอร์

## ทดสอบ

```
python tests/test_reading_logic.py
python tests/smoke_engine.py
python eval_accuracy.py <โฟลเดอร์ภาพ> labels.csv
```

## ข้อจำกัดที่ทราบ

- ใช้โหมดสาธิต (ถ่ายทุก 60 วินาที) ในการทดสอบ ยังไม่ได้ประเมินอายุแบตเตอรี่ในโหมดใช้งานจริง
- ด้านความปลอดภัยยังเป็นต้นแบบ: ผู้พัฒนาควรตั้งรหัสผ่านทุกตัวใน `.env` เอง และยังไม่มีการตรวจสิทธิ์ครบทุกจุดเชื่อมต่อ

## สัญญาอนุญาตและแหล่งที่มา

- โค้ดของโครงการ: ยังไม่ได้กำหนดสัญญาอนุญาต (ผู้วิจัยจะเลือกก่อนเผยแพร่) โปรดทราบว่า Ultralytics YOLOv8 ใช้สัญญา AGPL-3.0
- Ultralytics YOLOv8: AGPL-3.0 (https://github.com/ultralytics/ultralytics)
- ชุดข้อมูล Water Meter Digit (Roboflow Universe): CC BY 4.0 (https://universe.roboflow.com/water-meter-digit/water-meter-digit)
