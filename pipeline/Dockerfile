# Pipeline service — runs YOLO detection + tracking on video files.
# Uses Python 3.11 with PyTorch CPU build (sufficient for the challenge;
# GPU support can be added later by switching base image).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# System deps for OpenCV (libGL etc.)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install PyTorch CPU first (smaller download, no CUDA needed for this image)
RUN pip install --no-cache-dir \
    torch==2.5.1 torchvision==0.20.1 \
    --index-url https://download.pytorch.org/whl/cpu

# Then the rest of the deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-download YOLO11n weights so runtime is offline-safe
RUN python -c "from ultralytics import YOLO; YOLO('yolo11n.pt')"

COPY . .

# Default command — runs the detection test on CAM 3
CMD ["python", "test_detection.py"]