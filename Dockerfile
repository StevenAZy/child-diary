# Child Diary - Flask + Gunicorn
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# ffmpeg: MOV->MP4 转换 / 视频缩略图
# imagemagick: HEIC 转换备用方案 (convert)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg imagemagick \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py backup.py nas_summary.py ./
COPY templates/ templates/
COPY static/ static/

# 与宿主机 steven (uid 1000) 保持一致，保证挂载目录可写
RUN useradd -u 1000 -m appuser \
    && mkdir -p /data/uploads /app/backups \
    && chown -R appuser:appuser /app /data

USER appuser

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/login', timeout=5)" || exit 1

CMD ["gunicorn", "-w", "2", "-b", "0.0.0.0:5000", \
     "--timeout", "300", \
     "--limit-request-line", "0", "--limit-request-field_size", "0", \
     "--access-logfile", "-", \
     "app:app"]