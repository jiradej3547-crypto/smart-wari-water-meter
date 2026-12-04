from ultralytics import YOLO

if __name__ == '__main__':
    # โหลดโมเดลตั้งต้น yolov8n
    model = YOLO('yolov8n.pt')

    # สั่งเริ่มเทรนโดยชี้ไปที่ไฟล์ data.yaml ในโฟลเดอร์ Dataset
    model.train(
        data='water meter digit.v3i.yolov8/data.yaml',
        epochs=25,
        imgsz=640,
        batch=8,
        device='cpu'  # หากมีการ์ดจอ NVIDIA ให้เปลี่ยนเป็น device=0
    )