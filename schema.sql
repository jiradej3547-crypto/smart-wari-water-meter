-- Smart WARI: สร้างตารางหลักในฐานข้อมูล water_meter_db
-- ใช้: createdb water_meter_db แล้วรันไฟล์นี้ (psql -d water_meter_db -f schema.sql หรือวางใน Query Tool ของ pgAdmin)
-- ตารางที่เหลือ (meter_baseline, reading_review, reading_corrections, system_settings, eval_rounds)
-- โปรแกรมสร้างให้เองตอนเริ่มเซิร์ฟเวอร์หรือตอนรันสคริปต์ที่เกี่ยวข้อง

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS meters (
    device_id        VARCHAR(50) PRIMARY KEY,
    house_no         VARCHAR(50) NOT NULL,
    zone             VARCHAR(50),
    geom             geometry(Point, 4326),
    created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    initial_reading  NUMERIC(10,3),
    battery_pct      REAL,
    battery_v        REAL,
    battery_at       TIMESTAMP,
    pending_command  VARCHAR(30),
    command_at       TIMESTAMP,
    command_sent_at  TIMESTAMP,
    command_ack_at   TIMESTAMP
);

CREATE TABLE IF NOT EXISTS water_readings (
    reading_id      SERIAL PRIMARY KEY,
    device_id       VARCHAR(50),
    reading_val     NUMERIC(10,3) NOT NULL,
    raw_text        VARCHAR(20),
    confidence      NUMERIC(5,2),
    angle_used      INTEGER,
    image_path      VARCHAR(255),
    recorded_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    ocr_digits      INTEGER,
    digit_confs     TEXT,
    annotated_path  VARCHAR(255),
    frames_used     INTEGER,
    note            TEXT,
    flags           TEXT,
    corrected_from  NUMERIC(10,3),
    corrected_at    TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pipelines (
    pipe_id    SERIAL PRIMARY KEY,
    pipe_name  VARCHAR(100),
    pipe_type  VARCHAR(50),
    geom       geometry(LineString, 4326)
);

CREATE TABLE IF NOT EXISTS users (
    user_id        SERIAL PRIMARY KEY,
    username       VARCHAR(50) NOT NULL UNIQUE,
    password_hash  VARCHAR(100) NOT NULL,
    role           VARCHAR(20) NOT NULL DEFAULT 'resident',
    device_id      VARCHAR(50),
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
