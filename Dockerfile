FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MALLOC_ARENA_MAX=2
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && groupadd -g 10000 hub && useradd -u 10000 -g 10000 -M hub && mkdir -p /data && chown 10000:10000 /data
COPY hub ./hub
# The installer uses umask 077. Normalize only packaged source, not persisted secrets.
RUN chmod 755 /app && chmod 644 /app/requirements.txt && chmod -R a=rX,u+w /app/hub
USER 10000:10000
# Verify imports with the actual unprivileged runtime UID at build time.
RUN python -c "from pathlib import Path; import hub.store, hub.auth, hub.projects, hub.web; Path('/app/requirements.txt').read_bytes()"
EXPOSE 8080
CMD ["uvicorn","hub.server:app","--host","0.0.0.0","--port","8080","--no-access-log","--no-proxy-headers"]
