# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# The one image for the server side: the camera server and the telemetry
# server both run from it. It holds the Python packages and the YOLO weights.
# The code is NOT copied in: server.sh mounts this folder at /app/v2, so
# editing config.py never needs a rebuild.
#
#     docker build -t app-layer-server docker/
#
# torch comes from the CUDA 12.4 wheel index and bundles its own CUDA runtime,
# so a plain Python base is enough. To use the GPU the host needs an NVIDIA
# driver and nvidia-container-toolkit (server.sh adds --gpus all when it finds
# nvidia-smi). Without a GPU the same image runs on the CPU, about 10x slower.
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cu124 \
        torch torchvision
RUN pip install --no-cache-dir ultralytics==8.4.95 pillow pi-heif

# The weights, fetched once here so the server never downloads at run time.
# CAMERA_SERVER_MODEL in config.py names this file, relative to /app.
RUN python -c "from ultralytics import YOLO; YOLO('yolo12n.pt')"

CMD ["python3", "-u", "/app/v2/apps/video_analytics/server.py"]
