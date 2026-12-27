ARG BUILD_FROM=python:3.13-slim
FROM ${BUILD_FROM}

WORKDIR /app

COPY requirements.txt /app/requirements.txt

RUN apt-get update && apt-get install -y --no-install-recommends \
        dbus \
        bluez \
        libdbus-1-3 \
        gcc \
        libc6-dev \
        linux-libc-dev \
    && pip install --no-cache-dir -r /app/requirements.txt \
    && apt-get purge -y --auto-remove gcc libc6-dev linux-libc-dev \
    && rm -rf /var/lib/apt/lists/*

COPY . /app

ENV PYTHONUNBUFFERED=1 \
    ENABLE_STDIN=false \
    HOST=0.0.0.0 \
    PORT=8000

EXPOSE 8000

CMD ["python", "run.py"]
