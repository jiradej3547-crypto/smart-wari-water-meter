/*
  ============================================================
  Smart WARI ESP32-CAM Firmware  v1.6
  (กล้อง OV3660: ถ่ายภาพดิบ RGB565 แล้วแปลงเป็น JPEG ด้วยซอฟต์แวร์)
  บอร์ด: AI-Thinker ESP32-CAM (Arduino-ESP32 core 3.x)
  ต้องตั้ง Tools -> PSRAM: Enabled

  สิ่งที่เปลี่ยนจาก v1.5
    - โหมดใช้งานจริงถ่าย 4 รอบ/วัน: 06:00, 12:00, 18:00, 23:55 (เดิม 2 รอบ)
    - โหมดสาธิต/ใช้งานจริงสลับจากเว็บได้ (บัญชี dev): เซิร์ฟเวอร์ใส่ "mode" ในคำตอบ /upload
      บอร์ดจำไว้ใน NVS ไม่ต้องแฟลชใหม่ DEMO_MODE เหลือเป็นค่าเริ่มต้นตอนแฟลชครั้งแรก
    - รับคำสั่ง "open_portal" จากเว็บ (ปุ่ม "เปิด Wi-Fi ตั้งค่า"): ตอบ /api/command-ack
      แล้วเปิด Wi-Fi "Smart WARI" ค้างไว้ 10 นาที จากนั้นกลับไปหลับตามปกติ
    - คงของเดิมจาก v1.5: RGB565 + frame2jpg, วัดแบตเตอรี่ที่ IO14, ปิด Brownout

  สัญญาณไฟ:
   แฟลชเร็ว 5 ครั้ง = ต่อ Wi-Fi สำเร็จ | แฟลชช้า 2 ครั้ง = ต่อเซิร์ฟเวอร์ได้
   LED แดง: เร็ว 10 = Wi-Fi ไม่ติด | เร็ว 6 = เซิร์ฟเวอร์ไม่ตอบ | เร็ว 7 = กล้องเปิดไม่ได้
            1 สั้น = ลงทะเบียนสำเร็จ | ช้า 4 = ลงทะเบียนไม่สำเร็จ
            1 ยาว = บันทึกค่าแล้ว | 2 ครั้ง = รอตรวจ | 3 ครั้ง = ส่งล้มเหลว

  เข้าโหมดตั้งค่าใหม่: เปิด-ปิดไฟ 5 ครั้งติดกัน (แต่ละครั้งไม่เกิน 4 วินาที)
  Factory Reset (ปิดใช้งานอยู่ ตั้ง FACTORY_RESET_ENABLED เป็น 1 เพื่อเปิด):
  ต่อ GPIO13 ลง GND ค้างไว้ แล้วเสียบไฟ/กดรีเซ็ต ค้าง 3 วินาที
  ============================================================
*/
#include "esp_camera.h"
#include "img_converters.h"
#include "esp_system.h"
#include "soc/soc.h"
#include "soc/rtc_cntl_reg.h"
#include <WiFi.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <time.h>
#include <HTTPClient.h>
#include "driver/rtc_io.h"

// ======================= กันไฟตก =======================
#define DISABLE_BROWNOUT      1
#define CAM_XCLK_HZ           10000000
#define WIFI_TX_POWER         WIFI_POWER_11dBm

// ======================= โหมดการทำงาน =======================
// DEMO_MODE เป็นแค่ค่าเริ่มต้นตอนแฟลชใหม่ (0 = ใช้งานจริง) หลังจากนั้นเว็บ (บัญชี dev) เลือกโหมดได้
#define DEMO_MODE             0
#define DEMO_INTERVAL_SEC     60

// ======================= ตั้งเวลา (โหมดใช้งานจริง) =======================
#define SLOT_COUNT            4
#define SLOT1_SEC             (6UL * 3600UL)                // 06:00
#define SLOT2_SEC             (12UL * 3600UL)               // 12:00
#define SLOT3_SEC             (18UL * 3600UL)               // 18:00
#define SLOT4_SEC             (23UL * 3600UL + 55UL * 60UL) // 23:55
#define SLOT_WINDOW_SEC       600
#define GMT_OFFSET_SEC        (7 * 3600)
#define NTP_SERVER_1          "pool.ntp.org"
#define NTP_SERVER_2          "time.google.com"

// ======================= พารามิเตอร์ทั่วไป =======================
#define FLASH_DUTY            6
#define WIFI_TIMEOUT_MS       20000
#define UPLOAD_RETRIES        3
#define UPLOAD_TIMEOUT_MS     120000   // รอเซิร์ฟเวอร์ประมวลผลภาพด้วย YOLOv8
#define SERVER_CHECK_MS       4000
#define FAIL_RETRY_SEC        600
#define PORTAL_TIMEOUT_MS     600000
#define CONFIG_AP_SSID        "Smart WARI"
#define CONFIG_BUTTON_PIN     13
#define FACTORY_RESET_ENABLED 0        // <<< แก้ (เพิ่มใหม่) 0 = ปิดการล้างค่าด้วย GPIO13
#define STATUS_LED_PIN        33

#define POWER_CYCLES_FOR_SETUP  5
#define POWER_CYCLE_WINDOW_MS   4000

#define BATTERY_MONITOR_ENABLED  1       // ต่อวงจรแบ่งแรงดันเข้า IO14 แล้ว
#define BATTERY_ADC_PIN          14
#define BATTERY_DIVIDER_RATIO    2.0f    // ปรับเทียบกับมัลติมิเตอร์ตามขั้นตอนที่แนะนำ
#define BATTERY_MIN_V            3.0f
#define BATTERY_MAX_V            4.2f

// ======================= ถ่ายหลายเฟรมต่อรอบ =======================
#define BURST_FRAMES          3
#define BURST_GAP_MS          200
#define CAM_FRAME_SIZE        FRAMESIZE_SVGA   // 800x600
#define SW_JPEG_QUALITY       85               // frame2jpg: ยิ่งมากยิ่งชัด (1-100)
#define CAM_SHARPNESS         2
#define CAM_AE_LEVEL          1
#define CAM_CONTRAST          1
#define WARMUP_FRAMES         5

enum UploadResult { UP_FAIL = 0, UP_SAVED = 1, UP_REVIEW = 2 };

// ======================= Pin กล้อง AI-THINKER =======================
#define PWDN_GPIO_NUM     32
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM      0
#define SIOD_GPIO_NUM     26
#define SIOC_GPIO_NUM     27
#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       21
#define Y4_GPIO_NUM       19
#define Y3_GPIO_NUM       18
#define Y2_GPIO_NUM        5
#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22
#define FLASH_GPIO_NUM     4

RTC_DATA_ATTR uint32_t bootCount = 0;
RTC_DATA_ATTR int      lastSlot  = -1;
RTC_DATA_ATTR uint32_t failCount = 0;

struct DeviceConfig {
  bool   valid = false;
  String ssid, pass, meter, host, initialReading, zone;
  int    port = 8000;
  float  lat = 0, lng = 0;
  bool   initDone = false;
  bool   regDone  = false;
  bool   demo     = DEMO_MODE;   // โหมดสาธิต (ถ่ายทุก DEMO_INTERVAL_SEC) เว็บสั่งเปลี่ยนได้
} cfg;

bool pendingPortal = false;      // เซิร์ฟเวอร์สั่ง open_portal มาในคำตอบ /upload

Preferences prefs;
WebServer   server(80);
DNSServer   dnsServer;
String      scanOptions;
bool        cameraReady = false;
bool        flashAttached = false;
float       batteryVoltage = -1;
volatile uint8_t lastDiscReason = 0;

void setFlashBrightness(int duty);

// =====================================================================
void blinkLed(int times, int ms = 120) {
  for (int i = 0; i < times; i++) {
    digitalWrite(STATUS_LED_PIN, LOW);
    delay(ms);
    digitalWrite(STATUS_LED_PIN, HIGH);
    delay(ms);
  }
}

void blinkFlash(int times, int ms = 120) {
  if (cameraReady && flashAttached) {
    for (int i = 0; i < times; i++) {
      setFlashBrightness(40);
      delay(ms);
      setFlashBrightness(0);
      delay(ms);
    }
    return;
  }
  pinMode(FLASH_GPIO_NUM, OUTPUT);
  for (int i = 0; i < times; i++) {
    digitalWrite(FLASH_GPIO_NUM, HIGH);
    delay(ms);
    digitalWrite(FLASH_GPIO_NUM, LOW);
    delay(ms);
  }
}

void releaseHolds() {
  rtc_gpio_hold_dis(GPIO_NUM_32);
  rtc_gpio_hold_dis(GPIO_NUM_4);
}

#if BATTERY_MONITOR_ENABLED
// อ่านเป็นมิลลิโวลต์ตามค่าปรับเทียบของชิป
// ต้องเรียกก่อนเปิด Wi-Fi เสมอ (IO14 อยู่ใน ADC2 ซึ่งใช้พร้อม Wi-Fi ไม่ได้)
float readBatteryVoltage() {
  analogSetPinAttenuation(BATTERY_ADC_PIN, ADC_11db);  // อ่านได้ถึงราว 3.1 V
  analogReadMilliVolts(BATTERY_ADC_PIN);               // อ่านทิ้ง 1 ครั้งก่อน
  uint32_t sum = 0;
  const int N = 16;
  for (int i = 0; i < N; i++) {
    sum += analogReadMilliVolts(BATTERY_ADC_PIN);
    delay(5);
  }
  float vAdc = (sum / (float)N) / 1000.0f;
  Serial.printf("[BATTERY] แรงดันที่ขา ADC = %.3f V\n", vAdc);   // ใช้ปรับเทียบ
  return vAdc * BATTERY_DIVIDER_RATIO;
}
#endif

int batteryPercentFromVoltage(float v) {
  if (v <= 0) return -1;
  float pct = (v - BATTERY_MIN_V) / (BATTERY_MAX_V - BATTERY_MIN_V) * 100.0f;
  if (pct < 0) pct = 0;
  if (pct > 100) pct = 100;
  return (int)(pct + 0.5f);
}

// =====================================================================
void loadConfig() {
  prefs.begin("meter_cfg", true);
  cfg.ssid           = prefs.getString("ssid", "");
  cfg.pass           = prefs.getString("pass", "");
  cfg.meter          = prefs.getString("meter", "");
  cfg.host           = prefs.getString("host", "");
  cfg.initialReading = prefs.getString("init_rd", "");
  cfg.port           = prefs.getInt("port", 8000);
  cfg.lat            = prefs.getFloat("lat", 0);
  cfg.lng            = prefs.getFloat("lng", 0);
  cfg.initDone       = prefs.getBool("init_done", false);
  cfg.zone           = prefs.getString("zone", "A");
  cfg.regDone        = prefs.getBool("reg_done", false);
  cfg.demo           = prefs.getBool("demo", DEMO_MODE);
  prefs.end();
  cfg.valid = (cfg.ssid.length() > 0 && cfg.meter.length() > 0 && cfg.host.length() > 0);
}

void saveConfig(const String& ssid, const String& pass, const String& meter,
                const String& host, const String& initialReading, const String& zone, int port, float lat, float lng) {
  prefs.begin("meter_cfg", false);
  prefs.putString("ssid", ssid);
  prefs.putString("pass", pass);
  prefs.putString("meter", meter);
  prefs.putString("host", host);
  prefs.putString("init_rd", initialReading);
  prefs.putString("zone", zone);
  prefs.putInt("port", port);
  prefs.putFloat("lat", lat);
  prefs.putFloat("lng", lng);
  prefs.putBool("init_done", false);
  prefs.putBool("reg_done", false);
  prefs.end();
}

void checkFactoryReset() {
  pinMode(CONFIG_BUTTON_PIN, INPUT_PULLUP);
  delay(50);
  if (digitalRead(CONFIG_BUTTON_PIN) != LOW) return;

  Serial.println("[RESET] ตรวจพบการกดค้าง... รอ 3 วินาที");
  uint32_t t0 = millis();
  while (digitalRead(CONFIG_BUTTON_PIN) == LOW && millis() - t0 < 3000) delay(50);

  if (digitalRead(CONFIG_BUTTON_PIN) == LOW) {
    prefs.begin("meter_cfg", false);
    prefs.clear();
    prefs.end();
    Serial.println("[RESET] ล้างค่าตั้งค่าทั้งหมดแล้ว");
    blinkLed(5, 80);
    ESP.restart();
  }
}

bool checkPowerCycleSetup() {
  if (esp_reset_reason() != ESP_RST_POWERON) return false;

  Preferences pc;
  pc.begin("pwr_cycle", false);
  uint8_t n = pc.getUChar("n", 0) + 1;

  if (n >= POWER_CYCLES_FOR_SETUP) {
    pc.putUChar("n", 0);
    pc.end();
    Serial.println("[PWR] ครบ 5 รอบ เข้าโหมดตั้งค่า (ไม่ลบค่าเดิม)");
    return true;
  }

  pc.putUChar("n", n);
  pc.end();
  Serial.printf("[PWR] นับรอบเปิดเครื่อง %u/%d\n", n, POWER_CYCLES_FOR_SETUP);
  blinkLed(n, 100);
  delay(POWER_CYCLE_WINDOW_MS);

  pc.begin("pwr_cycle", false);
  pc.putUChar("n", 0);
  pc.end();
  return false;
}

// =====================================================================
String htmlEscape(const String& s) {
  String o = s;
  o.replace("&", "&amp;");
  o.replace("\"", "&quot;");
  o.replace("<", "&lt;");
  o.replace(">", "&gt;");
  return o;
}

String buildForm(const String& msg = "") {
  String h;
  h += F("<!DOCTYPE html><html lang='th'><head><meta charset='UTF-8'>"
         "<meta name='viewport' content='width=device-width,initial-scale=1'>"
         "<title>Smart WARI Setup</title><style>"
         "body{font-family:sans-serif;background:#f1f5f9;margin:0;padding:16px;color:#0f172a}"
         ".c{max-width:420px;margin:auto;background:#fff;border-radius:16px;padding:20px;box-shadow:0 2px 10px #0001}"
         "h2{margin:0 0 4px;color:#0284c7}p{margin:0 0 14px;font-size:13px;color:#64748b}"
         "label{display:block;font-size:13px;font-weight:600;margin:10px 0 4px}"
         "input{width:100%;box-sizing:border-box;padding:10px;border:1px solid #cbd5e1;border-radius:10px;font-size:15px}"
         "button{width:100%;margin-top:18px;padding:12px;border:0;border-radius:10px;background:#0284c7;color:#fff;font-size:16px;font-weight:700}"
         ".r{display:flex;gap:8px}.r>div{flex:1}.e{color:#dc2626;font-size:13px;margin-bottom:8px}"
         "</style></head><body><div class='c'>"
         "<h2>Smart WARI Setup</h2><p>ตั้งค่ามิเตอร์</p>");
  if (msg.length()) h += "<div class='e'>" + msg + "</div>";

  h += F("<form method='POST' action='/save'>");
  h += F("<label>ชื่อ Wi-Fi (2.4 GHz)</label><input name='ssid' list='nets' required value='");
  h += htmlEscape(cfg.ssid) + "'><datalist id='nets'>" + scanOptions + "</datalist>";
  h += F("<label>รหัสผ่าน Wi-Fi</label><input name='pass' type='password' value='");
  h += htmlEscape(cfg.pass) + "'>";
  h += F("<label>รหัสประจำมิเตอร์ (Meter ID)</label><input name='meter' required placeholder='meter_001' value='");
  h += htmlEscape(cfg.meter) + "'>";
  h += F("<label>โซน (เช่น A, B, C)</label><input name='zone' maxlength='10' required placeholder='A' value='");
  h += htmlEscape(cfg.zone.length() ? cfg.zone : String("A")) + "'>";
  h += F("<label>ค่ามิเตอร์เริ่มต้น (0000.000 - 9999.999)</label><input name='init_rd' inputmode='decimal' placeholder='เช่น 0123.456' value='");
  h += htmlEscape(cfg.initialReading) + "'>";
  h += F("<div class='r'><div><label>ละติจูด (Lat)</label><input name='lat' inputmode='decimal' required placeholder='16.7462' value='");
  h += (cfg.lat != 0 ? String(cfg.lat, 6) : "") + F("'></div><div><label>ลองจิจูด (Lng)</label><input name='lng' inputmode='decimal' required placeholder='100.1996' value='");
  h += (cfg.lng != 0 ? String(cfg.lng, 6) : "") + F("'></div></div>");
  h += F("<div class='r'><div style='flex:2'><label>IP เซิร์ฟเวอร์</label><input name='host' required placeholder='192.168.1.50' value='");
  h += htmlEscape(cfg.host) + F("'></div><div><label>Port</label><input name='port' inputmode='numeric' value='");
  h += String(cfg.port) + F("'></div></div>");
  h += F("<button type='submit'>บันทึกและเริ่มทำงาน</button></form></div></body></html>");
  return h;
}

// returnOnTimeout = true: ใช้ตอนเว็บสั่งเปิด (หมดเวลาแล้วคืนการทำงานให้ผู้เรียกไปหลับต่อ)
//                   false: ใช้ตอนตั้งค่าครั้งแรก/เปิดปิดไฟ 5 ครั้ง (หมดเวลาแล้วหลับ 5 นาที)
void runConfigPortal(bool returnOnTimeout = false) {
  Serial.println("[PORTAL] เข้าสู่โหมดตั้งค่า (AP Mode)");
  WiFi.mode(WIFI_AP_STA);

  int n = WiFi.scanNetworks();
  scanOptions = "";
  for (int i = 0; i < n; i++) {
    scanOptions += "<option value=\"" + htmlEscape(WiFi.SSID(i)) + "\">";
  }

  WiFi.softAP(CONFIG_AP_SSID);
  delay(300);
  IPAddress ip = WiFi.softAPIP();
  dnsServer.start(53, "*", ip);

  Serial.print("[PORTAL] เชื่อมต่อ Wi-Fi: ");
  Serial.print(CONFIG_AP_SSID);
  Serial.print("  แล้วเปิด http://");
  Serial.println(ip);

  server.on("/", HTTP_GET, []() { server.send(200, "text/html; charset=utf-8", buildForm()); });

  server.on("/save", HTTP_POST, []() {
    String ssid           = server.arg("ssid");
    String pass           = server.arg("pass");
    String meter          = server.arg("meter");
    String host           = server.arg("host");
    String initialReading = server.arg("init_rd");
    String zone           = server.arg("zone");
    int    port           = server.arg("port").toInt();
    float  lat            = server.arg("lat").toFloat();
    float  lng            = server.arg("lng").toFloat();
    ssid.trim(); meter.trim(); host.trim(); initialReading.trim(); zone.trim(); zone.toUpperCase();
    if (zone.isEmpty()) zone = "A";
    if (zone.length() > 10) zone = zone.substring(0, 10);

    float ir = initialReading.toFloat();
    if (initialReading.length() && (ir < 0 || ir > 9999.999)) {
      server.send(400, "text/html; charset=utf-8", buildForm("ค่ามิเตอร์ต้องอยู่ระหว่าง 0000.000 - 9999.999"));
      return;
    }
    if (initialReading.length()) initialReading = String(ir, 3);

    if (ssid.isEmpty() || meter.isEmpty() || host.isEmpty()) {
      server.send(400, "text/html; charset=utf-8", buildForm("กรุณากรอกข้อมูลที่จำเป็นให้ครบ"));
      return;
    }
    if (lat < -90 || lat > 90 || lng < -180 || lng > 180 || (lat == 0 && lng == 0)) {
      server.send(400, "text/html; charset=utf-8", buildForm("พิกัดไม่ถูกต้อง"));
      return;
    }
    if (port <= 0 || port > 65535) port = 8000;

    saveConfig(ssid, pass, meter, host, initialReading, zone, port, lat, lng);
    server.send(200, "text/html; charset=utf-8",
                "<html><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'></head>"
                "<body style='font-family:sans-serif;text-align:center;padding:40px'>"
                "<h2 style='color:#059669'>บันทึกสำเร็จ</h2><p>บอร์ดกำลังรีสตาร์ท ต่อ Wi-Fi และลงทะเบียนกับเซิร์ฟเวอร์ให้อัตโนมัติ<br>บัญชีลูกบ้านจะถูกสร้างให้ (รหัสเริ่มต้น 123456)</p></body></html>");
    delay(1500);
    ESP.restart();
  });

  server.onNotFound([]() {
    server.sendHeader("Location", String("http://") + WiFi.softAPIP().toString(), true);
    server.send(302, "text/plain", "");
  });

  server.begin();

  uint32_t t0 = millis();
  while (millis() - t0 < PORTAL_TIMEOUT_MS) {
    dnsServer.processNextRequest();
    server.handleClient();
    if ((millis() / 500) % 2 == 0) digitalWrite(STATUS_LED_PIN, LOW);
    else digitalWrite(STATUS_LED_PIN, HIGH);
    delay(5);
  }

  digitalWrite(STATUS_LED_PIN, HIGH);
  if (returnOnTimeout) {
    Serial.println("[PORTAL] หมดเวลา ปิดหน้าตั้งค่า กลับไปหลับตามปกติ");
    server.stop();
    dnsServer.stop();
    WiFi.softAPdisconnect(true);
    return;
  }
  Serial.println("[PORTAL] หมดเวลา เข้าสู่โหมดหลับ 5 นาที");
  WiFi.mode(WIFI_OFF);
  esp_sleep_enable_timer_wakeup(300ULL * 1000000ULL);
  esp_deep_sleep_start();
}

// =====================================================================
void onWiFiEvent(arduino_event_id_t event, arduino_event_info_t info) {
  if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    lastDiscReason = info.wifi_sta_disconnected.reason;
  }
}

String wifiFailReason() {
  switch (lastDiscReason) {
    case 0:   return "ไม่มีข้อมูลเหตุผล (หมดเวลารอ)";
    case 201: return "ไม่พบชื่อ Wi-Fi นี้ (ชื่อผิด / อยู่ไกลเกิน / เป็นคลื่น 5GHz ซึ่ง ESP32 ใช้ไม่ได้)";
    case 202:
    case 15:
    case 2:
    case 204: return "รหัสผ่าน Wi-Fi ไม่ถูกต้อง หรือยืนยันตัวตนไม่ผ่าน";
    case 205: return "เชื่อมต่อไม่สำเร็จ (AP ปฏิเสธ)";
    default:  return "รหัสเหตุผล " + String(lastDiscReason);
  }
}

bool connectWiFi() {
  WiFi.persistent(false);
  WiFi.onEvent(onWiFiEvent);
  WiFi.mode(WIFI_STA);
  WiFi.setTxPower(WIFI_TX_POWER);
  lastDiscReason = 0;
  WiFi.begin(cfg.ssid.c_str(), cfg.pass.c_str());

  Serial.printf("[WiFi] กำลังเชื่อมต่อ \"%s\" (รอได้สูงสุด %d วินาที)", cfg.ssid.c_str(), WIFI_TIMEOUT_MS / 1000);

  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < WIFI_TIMEOUT_MS) {
    digitalWrite(STATUS_LED_PIN, ((millis() / 400) % 2 == 0) ? LOW : HIGH);
    delay(250);
    Serial.print(".");
  }
  digitalWrite(STATUS_LED_PIN, HIGH);
  Serial.println();

  if (WiFi.status() == WL_CONNECTED) {
    Serial.println("[WiFi] *** เชื่อมต่อ Wi-Fi สำเร็จ ***");
    Serial.print("[WiFi] IP บอร์ด = ");
    Serial.println(WiFi.localIP());
    Serial.print("[WiFi] เกตเวย์  = ");
    Serial.println(WiFi.gatewayIP());
    Serial.printf("[WiFi] ความแรงสัญญาณ (RSSI) = %d dBm\n", WiFi.RSSI());
    return true;
  }

  Serial.println("[WiFi] *** เชื่อมต่อ Wi-Fi ไม่สำเร็จ ***");
  Serial.print("[WiFi] สาเหตุ: ");
  Serial.println(wifiFailReason());
  return false;
}

bool checkServer() {
  Serial.printf("[SERVER] ทดสอบต่อ %s:%d ...\n", cfg.host.c_str(), cfg.port);
  WiFiClient c;
  bool ok = c.connect(cfg.host.c_str(), cfg.port, SERVER_CHECK_MS);
  c.stop();
  if (ok) {
    Serial.println("[SERVER] *** ต่อเซิร์ฟเวอร์ได้ ***");
  } else {
    Serial.println("[SERVER] *** ต่อเซิร์ฟเวอร์ไม่ได้ ***");
    Serial.println("[SERVER] ตรวจ: 1) เซิร์ฟเวอร์รันอยู่ด้วย --host 0.0.0.0  2) IP เครื่องเซิร์ฟเวอร์ตรงกับที่ตั้งไว้  3) ไฟร์วอลล์เปิดพอร์ต");
    Serial.printf("[SERVER] บอร์ดอยู่วง %s ส่วนเซิร์ฟเวอร์คือ %s\n",
                  WiFi.localIP().toString().c_str(), cfg.host.c_str());
  }
  return ok;
}

bool syncTime() {
  configTime(GMT_OFFSET_SEC, 0, NTP_SERVER_1, NTP_SERVER_2);
  uint32_t t0 = millis();
  while (time(nullptr) < 1700000000 && millis() - t0 < 12000) delay(200);
  bool ok = time(nullptr) >= 1700000000;
  if (ok) {
    struct tm t;
    time_t now = time(nullptr);
    localtime_r(&now, &t);
    Serial.printf("[TIME] %02d/%02d/%04d %02d:%02d:%02d\n",
                  t.tm_mday, t.tm_mon + 1, t.tm_year + 1900, t.tm_hour, t.tm_min, t.tm_sec);
  } else {
    Serial.println("[TIME] ซิงค์เวลาไม่สำเร็จ");
  }
  return ok;
}

// =====================================================================
static const long SLOTS[SLOT_COUNT] = { (long)SLOT1_SEC, (long)SLOT2_SEC, (long)SLOT3_SEC, (long)SLOT4_SEC };

long secondOfDay(const struct tm& t) {
  return t.tm_hour * 3600L + t.tm_min * 60L + t.tm_sec;
}

bool shouldCapture() {
  time_t now = time(nullptr);
  struct tm t;
  localtime_r(&now, &t);
  long sod = secondOfDay(t);

  for (int i = 0; i < SLOT_COUNT; i++) {
    if (sod >= SLOTS[i] && sod < SLOTS[i] + SLOT_WINDOW_SEC) {
      int id = t.tm_yday * SLOT_COUNT + i;
      if (id != lastSlot) {
        lastSlot = id;
        Serial.printf("[SCHEDULE] ถึงรอบถ่ายที่ %d\n", i + 1);
        return true;
      }
    }
  }

  for (int i = 0; i < SLOT_COUNT; i++) {
    long remaining = SLOTS[i] - sod;
    if (remaining > 0 && remaining <= 10) {
      Serial.printf("[SCHEDULE] รออีก %ld วินาทีถึงรอบถ่าย\n", remaining);
      delay(remaining * 1000 + 500);
      lastSlot = t.tm_yday * SLOT_COUNT + i;
      return true;
    }
  }
  return false;
}

uint32_t nextSleepSeconds() {
  time_t now = time(nullptr);
  struct tm t;
  localtime_r(&now, &t);
  long sod = secondOfDay(t);

  long next = -1;
  for (int i = 0; i < SLOT_COUNT; i++) {
    if (SLOTS[i] > sod + 3) { next = SLOTS[i]; break; }
  }
  long remaining = (next < 0) ? (86400L - sod + SLOTS[0]) : (next - sod);

  Serial.printf("[SCHEDULE] เหลือเวลาอีก %ld วินาทีถึงรอบถัดไป\n", remaining);

  if (remaining > 120) return remaining / 2;
  if (remaining > 12)  return remaining - 8;
  return 1;
}

// =====================================================================
//                              กล้อง
// =====================================================================
void setFlashBrightness(int duty) {
  duty = constrain(duty, 0, 255);
  if (flashAttached) ledcWrite(FLASH_GPIO_NUM, duty);
}

bool initCamera() {
  if (!psramFound()) {
    Serial.println("[CAMERA] ไม่พบ PSRAM (ต้องตั้ง Tools -> PSRAM: Enabled)");
    return false;
  }

  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer   = LEDC_TIMER_0;
  config.pin_d0       = Y2_GPIO_NUM;
  config.pin_d1       = Y3_GPIO_NUM;
  config.pin_d2       = Y4_GPIO_NUM;
  config.pin_d3       = Y5_GPIO_NUM;
  config.pin_d4       = Y6_GPIO_NUM;
  config.pin_d5       = Y7_GPIO_NUM;
  config.pin_d6       = Y8_GPIO_NUM;
  config.pin_d7       = Y9_GPIO_NUM;
  config.pin_xclk     = XCLK_GPIO_NUM;
  config.pin_pclk     = PCLK_GPIO_NUM;
  config.pin_vsync    = VSYNC_GPIO_NUM;
  config.pin_href     = HREF_GPIO_NUM;
  config.pin_sscb_sda = SIOD_GPIO_NUM;
  config.pin_sscb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn     = PWDN_GPIO_NUM;
  config.pin_reset    = RESET_GPIO_NUM;
  config.xclk_freq_hz = CAM_XCLK_HZ;
  config.pixel_format = PIXFORMAT_RGB565;   // ภาพดิบ แล้วแปลงเป็น JPEG เอง
  config.frame_size   = CAM_FRAME_SIZE;
  config.jpeg_quality = 12;                 // ไม่ได้ใช้ในโหมดนี้
  config.fb_count     = 1;
  config.grab_mode    = CAMERA_GRAB_WHEN_EMPTY;
  config.fb_location  = CAMERA_FB_IN_PSRAM;

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("[CAMERA] init ล้มเหลว 0x%x\n", err);
    return false;
  }

  sensor_t* s = esp_camera_sensor_get();
  if (s != NULL) {
    s->set_vflip(s, 0);
    s->set_hmirror(s, 1);
#define CAM_SET(fn, ...) do { if (s->fn) s->fn(s, __VA_ARGS__); } while (0)
    CAM_SET(set_lenc, 1);
    CAM_SET(set_exposure_ctrl, 1);
    CAM_SET(set_aec2, 1);
    CAM_SET(set_gain_ctrl, 1);
    CAM_SET(set_ae_level, CAM_AE_LEVEL);
    CAM_SET(set_contrast, CAM_CONTRAST);
    CAM_SET(set_sharpness, CAM_SHARPNESS);
    CAM_SET(set_gainceiling, GAINCEILING_4X);
#undef CAM_SET
    Serial.printf("[CAMERA] เซนเซอร์ PID = 0x%04x\n", s->id.PID);
  }

  // ผูกแฟลชหลังเปิดกล้อง กันชนช่อง LEDC กับ XCLK
  if (!flashAttached) {
    ledcAttach(FLASH_GPIO_NUM, 5000, 8);
    flashAttached = true;
  }
  ledcWrite(FLASH_GPIO_NUM, 0);

  cameraReady = true;
  Serial.println("[CAMERA] พร้อมใช้งาน (RGB565 -> JPEG)");
  return true;
}

struct Shot { uint8_t* buf; size_t len; };
Shot shots[BURST_FRAMES];
int  shotCount = 0;

void freeShots() {
  for (int i = 0; i < shotCount; i++) {
    if (shots[i].buf) free(shots[i].buf);
    shots[i].buf = nullptr;
    shots[i].len = 0;
  }
  shotCount = 0;
}

int captureBurst() {
  freeShots();
  setFlashBrightness(FLASH_DUTY);
  delay(1000);

  for (int i = 0; i < WARMUP_FRAMES; i++) {   // ทิ้งเฟรมแรก ๆ ให้ค่าแสงนิ่ง
    camera_fb_t* tmp = esp_camera_fb_get();
    if (tmp) esp_camera_fb_return(tmp);
    delay(150);
  }

  for (int i = 0; i < BURST_FRAMES; i++) {
    camera_fb_t* fb = esp_camera_fb_get();
    if (fb) {
      uint8_t* jpg = nullptr;
      size_t   jlen = 0;
      uint32_t t0 = millis();
      bool ok = frame2jpg(fb, SW_JPEG_QUALITY, &jpg, &jlen);
      esp_camera_fb_return(fb);
      if (ok && jpg && jlen > 0) {
        shots[shotCount].buf = jpg;     // ส่งต่อเจ้าของให้ shots (free ใน freeShots)
        shots[shotCount].len = jlen;
        shotCount++;
        Serial.printf("[CAPTURE] เฟรม %d: JPEG %u bytes (แปลง %u ms)\n", i + 1, (unsigned)jlen, (unsigned)(millis() - t0));
      } else {
        Serial.printf("[CAPTURE] เฟรม %d แปลง JPEG ไม่สำเร็จ\n", i + 1);
      }
    } else {
      Serial.printf("[CAPTURE] เฟรม %d ถ่ายไม่ได้\n", i + 1);
    }
    delay(BURST_GAP_MS);
  }

  setFlashBrightness(0);
  return shotCount;
}

void shutdownHardware() {
  freeShots();
  if (cameraReady) {
    esp_camera_deinit();
    cameraReady = false;
  }
  if (flashAttached) {
    ledcDetach(FLASH_GPIO_NUM);
    flashAttached = false;
  }
  pinMode(FLASH_GPIO_NUM, OUTPUT);
  digitalWrite(FLASH_GPIO_NUM, LOW);
  rtc_gpio_hold_en(GPIO_NUM_4);

  pinMode(PWDN_GPIO_NUM, OUTPUT);
  digitalWrite(PWDN_GPIO_NUM, HIGH);
  rtc_gpio_hold_en(GPIO_NUM_32);
}

// =====================================================================
String urlEnc(const String& s) {
  String o;
  const char* hex = "0123456789ABCDEF";
  for (size_t i = 0; i < s.length(); i++) {
    uint8_t c = s[i];
    if (isalnum(c) || c == '-' || c == '_' || c == '.') o += (char)c;
    else { o += '%'; o += hex[c >> 4]; o += hex[c & 15]; }
  }
  return o;
}

bool registerDevice() {
  HTTPClient http;
  http.setTimeout(15000);
  if (!http.begin(cfg.host, cfg.port, "/api/register-meter")) return false;
  http.addHeader("Content-Type", "application/x-www-form-urlencoded");
  String body = "device_id=" + urlEnc(cfg.meter) + "&zone=" + urlEnc(cfg.zone) +
                "&lat=" + String(cfg.lat, 6) + "&lng=" + String(cfg.lng, 6);
  if (cfg.initialReading.length()) body += "&initial_reading=" + urlEnc(cfg.initialReading);
  int code = http.POST(body);
  http.end();
  Serial.printf("[REGISTER] HTTP %d\n", code);
  if (code != 200) return false;
  prefs.begin("meter_cfg", false);
  prefs.putBool("reg_done", true);
  prefs.end();
  cfg.regDone = true;
  return true;
}

// =====================================================================
void markInitDone() {
  prefs.begin("meter_cfg", false);
  prefs.putBool("init_done", true);
  prefs.end();
  cfg.initDone = true;
}

// เซิร์ฟเวอร์ตอบ "mode":"demo" หรือ "mode":"normal" (เว็บบัญชี dev เป็นคนเลือก) เปลี่ยนเมื่อค่าต่างจากที่จำไว้
void applyServerMode(const String& resp) {
  bool wantDemo;
  if (resp.indexOf("\"mode\":\"demo\"") >= 0 || resp.indexOf("\"mode\": \"demo\"") >= 0) wantDemo = true;
  else if (resp.indexOf("\"mode\":\"normal\"") >= 0 || resp.indexOf("\"mode\": \"normal\"") >= 0) wantDemo = false;
  else return;   // ไม่มีฟิลด์ mode (เซิร์ฟเวอร์รุ่นเก่า) คงโหมดเดิม
  if (wantDemo == cfg.demo) return;
  cfg.demo = wantDemo;
  prefs.begin("meter_cfg", false);
  prefs.putBool("demo", wantDemo);
  prefs.end();
  Serial.printf("[MODE] เว็บสั่งเปลี่ยนเป็นโหมด%s\n", wantDemo ? "สาธิต" : "ใช้งานจริง");
}

// เซิร์ฟเวอร์ตอบ "command":"open_portal" เมื่อแอดมิน (dev) กดปุ่ม "เปิด Wi-Fi ตั้งค่า" บนเว็บ
void applyServerCommand(const String& resp) {
  if (resp.indexOf("\"command\":\"open_portal\"") >= 0 || resp.indexOf("\"command\": \"open_portal\"") >= 0) {
    pendingPortal = true;
    Serial.println("[COMMAND] เว็บสั่งเปิดหน้าตั้งค่า (open_portal)");
  }
}

// แจ้งเซิร์ฟเวอร์ว่ารับคำสั่งแล้ว (เซิร์ฟเวอร์จะล้างคำสั่งและแสดงเวลาบนเว็บ)
void sendCommandAck() {
  HTTPClient http;
  http.setTimeout(8000);
  if (!http.begin(cfg.host, cfg.port, "/api/command-ack")) return;
  http.addHeader("Content-Type", "application/x-www-form-urlencoded");
  int code = http.POST("device_id=" + urlEnc(cfg.meter));
  http.end();
  Serial.printf("[COMMAND] ack HTTP %d\n", code);
}

UploadResult uploadOnce() {
  WiFiClient client;
  if (!client.connect(cfg.host.c_str(), cfg.port, 8000)) {
    Serial.printf("[UPLOAD] ต่อเซิร์ฟเวอร์ %s:%d ไม่ได้\n", cfg.host.c_str(), cfg.port);
    return UP_FAIL;
  }

  const String boundary = "----SmartWARIBoundary7MA4YWxkTrZu0gW";
  auto field = [&](const char* name, const String& value) {
    return "--" + boundary + "\r\nContent-Disposition: form-data; name=\"" + String(name) +
           "\"\r\n\r\n" + value + "\r\n";
  };
  auto partHead = [&](int i) {
    return "--" + boundary + "\r\nContent-Disposition: form-data; name=\"file\"; filename=\"" +
           cfg.meter + "_" + String(i) + ".jpg\"\r\nContent-Type: image/jpeg\r\n\r\n";
  };

  String head;
  head += field("device_id", cfg.meter);
  head += field("lat", String(cfg.lat, 6));
  head += field("lng", String(cfg.lng, 6));
  head += field("zone", cfg.zone);
  head += field("rssi", String(WiFi.RSSI()));
  if (batteryVoltage > 0) {
    head += field("battery_v", String(batteryVoltage, 2));
    int pct = batteryPercentFromVoltage(batteryVoltage);
    if (pct >= 0) head += field("battery_pct", String(pct));
  }
  if (cfg.initialReading.length() > 0 && !cfg.initDone) {
    head += field("initial_reading", cfg.initialReading);
  }
  String tail = "--" + boundary + "--\r\n";

  size_t contentLen = head.length() + tail.length();
  for (int i = 0; i < shotCount; i++) contentLen += partHead(i).length() + shots[i].len + 2;

  client.print(String("POST /upload HTTP/1.1\r\n") +
               "Host: " + cfg.host + ":" + String(cfg.port) + "\r\n" +
               "Content-Type: multipart/form-data; boundary=" + boundary + "\r\n" +
               "Content-Length: " + String(contentLen) + "\r\n" +
               "Connection: close\r\n\r\n");
  client.print(head);

  for (int i = 0; i < shotCount; i++) {
    client.print(partHead(i));
    size_t sent = 0;
    while (sent < shots[i].len) {
      size_t n = min((size_t)1024, shots[i].len - sent);
      size_t w = client.write(shots[i].buf + sent, n);
      if (w == 0) {
        Serial.println("[UPLOAD] ส่งข้อมูลขาดช่วง");
        client.stop();
        return UP_FAIL;
      }
      sent += w;
    }
    client.print("\r\n");
  }
  client.print(tail);

  String resp;
  uint32_t t0 = millis();
  while ((client.connected() || client.available()) && millis() - t0 < UPLOAD_TIMEOUT_MS && resp.length() < 1500) {
    while (client.available() && resp.length() < 1500) resp += (char)client.read();
    delay(20);
  }
  client.stop();

  int code = 0;
  sscanf(resp.c_str(), "HTTP/1.%*d %d", &code);
  Serial.printf("[UPLOAD] เซิร์ฟเวอร์ตอบ HTTP %d\n", code);
  if (code != 200) return UP_FAIL;
  applyServerMode(resp);
  applyServerCommand(resp);
  if (resp.indexOf("\"saved\":true") >= 0 || resp.indexOf("\"saved\": true") >= 0) return UP_SAVED;
  return UP_REVIEW;
}

UploadResult uploadImage() {
  for (int i = 1; i <= UPLOAD_RETRIES; i++) {
    Serial.printf("[UPLOAD] ความพยายามที่ %d/%d\n", i, UPLOAD_RETRIES);
    UploadResult r = uploadOnce();
    if (r != UP_FAIL) return r;
    delay(2000);
  }
  return UP_FAIL;
}

// =====================================================================
void goToSleep(uint32_t sec, uint32_t compensateMs) {
  uint64_t us   = (uint64_t)sec * 1000000ULL;
  uint64_t used = (uint64_t)compensateMs * 1000ULL;
  us = (us > used + 1000000ULL) ? (us - used) : 1000000ULL;

  Serial.printf("[SLEEP] หลับ %.1f วินาที (รอบที่ %u)\n", us / 1e6, (unsigned)bootCount);
  Serial.flush();

  shutdownHardware();
  WiFi.disconnect(true);
  WiFi.mode(WIFI_OFF);
  digitalWrite(STATUS_LED_PIN, HIGH);

  esp_sleep_enable_timer_wakeup(us);
  esp_deep_sleep_start();
}

// =====================================================================
void setup() {
#if DISABLE_BROWNOUT
  WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG, 0);
#endif

  Serial.begin(115200);
  delay(500);
  releaseHolds();

  pinMode(STATUS_LED_PIN, OUTPUT);
  digitalWrite(STATUS_LED_PIN, HIGH);

#if BATTERY_MONITOR_ENABLED
  batteryVoltage = readBatteryVoltage();
  Serial.printf("[BATTERY] %.2f V (%d%%)\n", batteryVoltage, batteryPercentFromVoltage(batteryVoltage));
#endif

  bool coldBoot = (esp_sleep_get_wakeup_cause() != ESP_SLEEP_WAKEUP_TIMER);

  Serial.println();
  Serial.println("==============================");
  Serial.println(coldBoot ? "Smart WARI v1.6: เปิดเครื่อง (Cold Boot)" : "Smart WARI v1.6: ตื่นจาก Deep Sleep");
  Serial.printf("[PSRAM] found=%d  freeHeap=%u\n", psramFound(), (unsigned)ESP.getFreeHeap());
  Serial.println("==============================");

#if FACTORY_RESET_ENABLED                 // <<< แก้ (เดิมเรียก checkFactoryReset() ทุกครั้งที่เปิดเครื่อง)
  if (coldBoot) checkFactoryReset();
#endif

  if (coldBoot && checkPowerCycleSetup()) {
    loadConfig();
    runConfigPortal();
  }

  loadConfig();
  if (!cfg.valid) runConfigPortal();

  bootCount++;
  Serial.println(cfg.demo ? "โหมด: สาธิต (ถ่ายทุก 60 วินาที)" : "โหมด: ใช้งานจริง 4 รอบ/วัน (06:00, 12:00, 18:00, 23:55)");
  Serial.printf("[CONFIG] Meter=%s  Zone=%s  Lat=%.6f  Lng=%.6f  Server=%s:%d\n",
                cfg.meter.c_str(), cfg.zone.c_str(), cfg.lat, cfg.lng, cfg.host.c_str(), cfg.port);

  // ---------- 0) เปิดกล้องก่อนต่อ Wi-Fi ----------
  delay(500);
  bool camOk = initCamera();
  if (!camOk) {
    Serial.println("[CAMERA] ลองเปิดกล้องอีกครั้ง...");
    esp_camera_deinit();
    delay(800);
    camOk = initCamera();
  }
  if (!camOk) {
    Serial.println("[CAMERA] *** เปิดกล้องไม่สำเร็จ *** ตรวจ: PSRAM ต้อง Enabled, สายแพกล้อง, แหล่งจ่ายไฟ");
    blinkLed(7, 100);
  }
  delay(500);

  // ---------- 1) เชื่อมต่อ Wi-Fi ----------
  if (!connectWiFi()) {
    failCount++;
    blinkLed(10, 80);
    goToSleep(cfg.demo ? DEMO_INTERVAL_SEC : FAIL_RETRY_SEC, millis());
  }

  blinkFlash(5, 100);

  // ---------- 1.2) ทดสอบต่อเซิร์ฟเวอร์ ----------
  bool serverOk = checkServer();
  if (serverOk) {
    blinkFlash(2, 400);
  } else {
    blinkLed(6, 80);
  }

  // ---------- 1.5) ลงทะเบียนมิเตอร์ ----------
  if (!cfg.regDone && serverOk) {
    if (registerDevice()) {
      blinkLed(1, 150);
      Serial.println("[REGISTER] ลงทะเบียนสำเร็จ");
    } else {
      blinkLed(4, 200);
      Serial.println("[REGISTER] ยังลงทะเบียนไม่ได้ จะลองใหม่รอบหน้า");
    }
  }

  // ---------- 2) ตัดสินใจว่าจะถ่ายหรือไม่ ----------
  bool doCapture = true;

  if (!cfg.demo) {
    if (!syncTime()) {
      failCount++;
      blinkLed(3);
      goToSleep(FAIL_RETRY_SEC, millis());
    }
    doCapture = shouldCapture();
    if (coldBoot && bootCount == 1) {
      doCapture = true;
      Serial.println("[SCHEDULE] เปิดเครื่องครั้งแรก ถ่ายภาพยืนยันการติดตั้ง");
    }
  }

  // ---------- 3) ถ่ายหลายเฟรม + อัปโหลด ----------
  if (doCapture) {
    UploadResult ur = UP_FAIL;
    if (camOk && captureBurst() > 0) ur = uploadImage();
    freeShots();

    if (ur == UP_SAVED) {
      failCount = 0;
      if (cfg.initialReading.length() > 0 && !cfg.initDone) markInitDone();
      blinkLed(1, 800);
      Serial.println("[RESULT] เซิร์ฟเวอร์บันทึกค่าแล้ว");
    } else if (ur == UP_REVIEW) {
      failCount = 0;
      blinkLed(2, 250);
      Serial.println("[RESULT] ส่งภาพแล้ว แต่เซิร์ฟเวอร์ยังไม่แน่ใจค่า (รอเจ้าหน้าที่ตรวจ)");
    } else {
      failCount++;
      blinkLed(3);
      Serial.println("[RESULT] ส่งข้อมูลล้มเหลว");
    }
  } else {
    Serial.println("[SCHEDULE] ยังไม่ถึงรอบถ่าย กลับไปหลับ");
  }

  // ---------- 3.5) เว็บสั่งเปิดหน้าตั้งค่า ----------
  if (pendingPortal) {
    sendCommandAck();
    blinkLed(3, 150);
    shutdownHardware();            // ปิดกล้อง/แฟลชก่อน ลดไฟที่ใช้ระหว่างรอ
    runConfigPortal(true);         // เปิด Wi-Fi "Smart WARI" ค้าง 10 นาที แล้วกลับมาหลับต่อ
    pendingPortal = false;
    if (!cfg.demo) syncTime();     // เวลาอาจเดินไประหว่างรอ คำนวณรอบถัดไปใหม่ (ล้มเหลวก็ไม่เป็นไร)
  }

  // ---------- 4) หลับ ----------
  if (cfg.demo) goToSleep(DEMO_INTERVAL_SEC, millis());
  else          goToSleep(nextSleepSeconds(), 0);
}

void loop() {
}