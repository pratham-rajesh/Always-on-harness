# The always-on harness as one small container: the scripted engine needs no model, no GPU, ~256 MB RAM.
FROM python:3.12-slim

# git: so shell commands the agent may run (git status, git log) work. tzdata: AOH_TZ needs the zone database.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

# A non-root user. Its uid matches the usual first user on a Linux host, so bind-mounted
# folders (./data, ./workspace) are writable without chmod tricks.
RUN useradd --create-home --uid 1000 aoh

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    AOH_WEB_HOST=0.0.0.0

# Core dependencies only (not the optional `claude` extra), in their own layer so code edits rebuild fast.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# `python -m aoh` runs from /app, so the package is used straight from the source tree.
# The agent's workspace and the database are volumes in compose; config/ is mounted read-only there.
COPY aoh ./aoh
COPY config ./config
RUN mkdir -p data workspace && chown aoh:aoh data workspace
USER aoh

EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('AOH_WEB_PORT', '8787'), timeout=4)"

CMD ["python", "-m", "aoh", "run"]
