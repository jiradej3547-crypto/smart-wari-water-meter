"""ล้างรูปเก่าจากเวอร์ชันก่อน (uploads/history/) ที่ทำให้พื้นที่โตเรื่อย ๆ  รันครั้งเดียวหลังอัปเดตเป็น Smart WARI
ภาพต้นเดือน/ปัจจุบันของเดือนนี้จะถูกสร้างใหม่ในโฟลเดอร์ current/ และ baseline/ เมื่อมิเตอร์ส่งค่ารอบถัดไป

  python tools/cleanup_old_images.py          # ดูก่อนว่าจะลบอะไร (ไม่ลบจริง)
  python tools/cleanup_old_images.py --yes    # ลบจริง
"""
import os
import shutil
import sys

d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "uploads", "history")
if not os.path.isdir(d):
    sys.exit("ไม่มีโฟลเดอร์ uploads/history ไม่ต้องทำอะไร")
n = sum(len(f) for _, _, f in os.walk(d))
mb = sum(os.path.getsize(os.path.join(r, x)) for r, _, f in os.walk(d) for x in f) / 1e6
print(f"พบ {n} ไฟล์ ({mb:.1f} MB) ใน {os.path.normpath(d)}")
if "--yes" in sys.argv:
    shutil.rmtree(d)
    print("ลบแล้ว")
else:
    print("ยังไม่ลบ  (เพิ่ม --yes เพื่อลบจริง)")
