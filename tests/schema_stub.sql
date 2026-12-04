-- โครงสร้างจำลองจากภาพ pgAdmin ของผู้ใช้ สำหรับทดสอบ SQL เท่านั้น (ไม่มี PostGIS จริง จึงจำลอง ST_* ด้วย type point)
DROP TABLE IF EXISTS reading_review, meter_baseline, water_readings, meters, users, system_settings CASCADE;

CREATE OR REPLACE FUNCTION ST_MakePoint(x double precision, y double precision) RETURNS point AS $$ SELECT point(x, y) $$ LANGUAGE sql IMMUTABLE;
CREATE OR REPLACE FUNCTION ST_SetSRID(p point, srid int) RETURNS point AS $$ SELECT p $$ LANGUAGE sql IMMUTABLE;
CREATE OR REPLACE FUNCTION ST_X(p point) RETURNS double precision AS $$ SELECT p[0] $$ LANGUAGE sql IMMUTABLE;
CREATE OR REPLACE FUNCTION ST_Y(p point) RETURNS double precision AS $$ SELECT p[1] $$ LANGUAGE sql IMMUTABLE;
CREATE OR REPLACE FUNCTION ST_AsGeoJSON(p point) RETURNS text AS $$ SELECT '{"type":"Point","coordinates":[' || p[0] || ',' || p[1] || ']}' $$ LANGUAGE sql IMMUTABLE;

CREATE TABLE meters (
  device_id VARCHAR(50) PRIMARY KEY, house_no VARCHAR(50), zone VARCHAR(50), geom point,
  created_at TIMESTAMP DEFAULT NOW(), initial_reading NUMERIC(10,3));

CREATE TABLE water_readings (
  reading_id SERIAL PRIMARY KEY, device_id VARCHAR(50), reading_val NUMERIC(10,3),
  raw_text VARCHAR(20), confidence NUMERIC(5,2), angle_used INTEGER, image_path VARCHAR(255),
  recorded_at TIMESTAMP DEFAULT NOW());

CREATE TABLE users (user_id SERIAL PRIMARY KEY, username VARCHAR(50), password_hash VARCHAR(100), role VARCHAR(20), device_id VARCHAR(50));
CREATE TABLE system_settings (setting_key VARCHAR(50) PRIMARY KEY, setting_val VARCHAR(100) NOT NULL, description TEXT, updated_at TIMESTAMP DEFAULT NOW());
