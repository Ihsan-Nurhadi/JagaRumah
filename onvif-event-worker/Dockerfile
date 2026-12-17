FROM python:3.11-slim

RUN apt-get update \
  && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
  && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Unduh bobot YOLO11s-seg ONNX (~39 MB) tanpa perlu instalasi PyTorch (hemat RAM VPS)
RUN mkdir -p /app/models \
  && (curl -fSL --retry 3 -o /app/models/yolo11s-seg.onnx "https://huggingface.co/unileon-robotics/YOLO11-ONNX/resolve/main/yolo11s-seg.onnx" \
      || echo "[onvif-worker] Peringatan: gagal mengunduh model ONNX saat build, mount manual ke /app/models/yolo11s-seg.onnx")
COPY vehicle_detector.py .
COPY worker.py .

CMD ["python", "worker.py"]
