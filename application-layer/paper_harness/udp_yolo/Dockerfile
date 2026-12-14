FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu \
        torch torchvision

RUN pip install --no-cache-dir ultralytics pillow

ARG YOLO_MODEL=yolo12n.pt
ENV YOLO_MODEL=${YOLO_MODEL}
RUN python -c "from ultralytics import YOLO; YOLO('${YOLO_MODEL}')"

COPY server.py /app/server.py

ENV UDP_YOLO_PORT=9100 \
    UDP_YOLO_LOG=/app/log/udp_yolo_server.log

EXPOSE 9100/udp
CMD ["python3", "-u", "/app/server.py"]
