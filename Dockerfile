FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && groupadd -g 10000 hub && useradd -u 10000 -g 10000 -M hub && mkdir -p /data && chown 10000:10000 /data
COPY hub ./hub
USER 10000:10000
EXPOSE 8080
CMD ["uvicorn","hub.server:app","--host","0.0.0.0","--port","8080","--no-access-log","--no-proxy-headers"]
