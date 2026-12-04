-- ล้างข้อมูลทดสอบที่ผิดจากเวอร์ชันเก่า (รันใน pgAdmin ทีละส่วน ตรวจผลก่อนไปส่วนถัดไป)
-- ทุกคำสั่งที่ลบข้อมูลถูกคอมเมนต์ไว้ ให้ลบ "-- " หน้าบรรทัดเฉพาะที่ต้องการ

-- 0) สำรองก่อนเสมอ
CREATE TABLE IF NOT EXISTS water_readings_backup_20261015 AS TABLE water_readings;

-- 1) หาแถวที่น่าสงสัย: ค่ากระโดดหรือลดลงจากแถวก่อนหน้า
SELECT reading_id, device_id, reading_val, raw_text, confidence, recorded_at,
       reading_val - LAG(reading_val) OVER (PARTITION BY device_id ORDER BY recorded_at, reading_id) AS delta
FROM water_readings
ORDER BY device_id, recorded_at, reading_id;

-- 2) meter_001: เก็บแถว INITIAL (id 518, 4017.088) ลบแถวที่อ่านผิดหลังจากนั้น (519-525 ในภาพที่ส่งมา)
-- DELETE FROM water_readings WHERE device_id = 'meter_001' AND reading_id > 518;

-- 3) ล้างต้นเดือนที่เคยสร้างไว้ ระบบจะสร้างใหม่เองจากค่าแรกที่ผ่านการตรวจ
--    (ตาราง meter_baseline เกิดหลังเปิดเซิร์ฟเวอร์เวอร์ชันใหม่ครั้งแรก)
-- DELETE FROM meter_baseline;

-- 4) ดูรายการที่ระบบส่งเข้าคิวตรวจทาน
-- SELECT * FROM reading_review ORDER BY created_at DESC;

-- 5) ถ้ามิเตอร์ตัวไหนค่าแรกในระบบผิด (ไม่ตรงกับที่เห็นจริง) ให้แก้ค่าเริ่มต้นของมิเตอร์นั้น
--    แล้วลบแถวผิดตามข้อ 2 ภาพแรกที่ส่งเข้ามาใหม่จะถูกเทียบกับค่านี้
-- UPDATE meters SET initial_reading = 4017.088 WHERE device_id = 'meter_001';
