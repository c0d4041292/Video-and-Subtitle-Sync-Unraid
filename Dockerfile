FROM mwader/static-ffmpeg:7.1.1 AS ffmpeg

FROM python:3.13-slim
COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
RUN pip install --no-cache-dir numpy==2.5.3 onnxruntime==1.29.0
WORKDIR /app
COPY subsync /app/subsync
COPY web /app/web
COPY run.sh /app/run.sh
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ORT_DISABLE_TELEMETRY=1 HOME=/tmp \
    MEDIA_PATHS=/movies CONFIG_DIR=/config RESULTS_DB=/config/results.db PORT=8585
EXPOSE 8585
HEALTHCHECK --interval=60s --timeout=10s --start-period=15s \
  CMD ["python", "-c", "import os, urllib.request as u; u.urlopen(f\"http://127.0.0.1:{os.environ['PORT']}/healthz\", timeout=8)"]
CMD ["bash", "/app/run.sh"]
