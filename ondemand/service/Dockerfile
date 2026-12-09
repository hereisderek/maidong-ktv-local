# On-demand catalog service (standard library only).
#   docker build -t maidong-service ondemand/service
#   docker run -d -p 8080:8080 -v /srv/music:/music:ro -v /srv/music-instrumentals:/cache \
#     -v maidong-service-data:/data -e WORKER_URL=192.168.1.50:8780 -e WORKER_TOKEN=change-me -e SERVICE_TOKEN=change-me maidong-service
FROM python:3.12-slim
# mutagen is optional (embedded tags); without it titles and artists come from the file path
RUN pip install --no-cache-dir mutagen
COPY *.py pinyin.json /app/
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1 MUSIC_DIR=/music CACHE_DIR=/cache DATA_DIR=/data SERVICE_PORT=8080
VOLUME /cache /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8080/health',timeout=4)"
# Logging is off by default: add -e SERVICE_LOG=info (or debug) to see what it does.
ENTRYPOINT ["python", "/app/service.py"]
