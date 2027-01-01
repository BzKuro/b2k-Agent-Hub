FROM node:22-bookworm-slim
ARG CODEBUDDY_VERSION=2.192.0
RUN apt-get update && apt-get install -y --no-install-recommends python3 git ca-certificates curl bash && rm -rf /var/lib/apt/lists/* && npm install -g "@tencent-ai/codebuddy-code@${CODEBUDDY_VERSION}" && npm cache clean --force && groupadd -g 10001 buddy && useradd -m -u 10001 -g 10001 -s /bin/bash buddy
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY worker ./worker
COPY hub/__init__.py hub/options.py hub/usage.py hub/admin_protocol.py hub/limits.py hub/result_wire.py ./hub/
RUN mkdir -p /work /managed && chmod 755 /work /managed /app && chmod -R a=rX,u+w /app/worker /app/hub
# Collection and CLI subprocesses run as buddy, not the supervisor.
USER 10001:10001
RUN python3 -m worker.selftest
USER root
CMD ["python3","-m","worker.runner"]
