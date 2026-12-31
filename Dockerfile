# Pinned to Debian release + exact Python (a floating tag changes under you); pin a @sha256 digest for fully reproducible builds.
FROM python:3.14.10-slim-bookworm
# git: branch evidence (unblockd/branches.py) reads the projects' branches; without it that feature is off, nothing else changes.
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# Dependencies first (a cached layer), then the package itself (pyproject.toml: the unblockd, unblockd-web, unblockd-mcp
# commands). CMD stays `python -m` from /app, so compose's ./unblockd and ./static mounts win over the installed copy.
COPY requirements.txt requirements-db.txt requirements-images.txt ./
RUN pip install --no-cache-dir -r requirements.txt
# The database drivers are in the image (owner decision CORE-27 #13: one image, every connector works, no rebuild): their own
# layer, so `docker history` shows what they cost (about 24 MB installed, 5.4 MB of wheels: psycopg-binary, pymongo, dnspython).
RUN pip install --no-cache-dir -r requirements-db.txt
# Pillow (CORE-101): screenshots uploaded to tickets are stored as WebP. Its own layer too (a wheel with its image libraries bundled).
RUN pip install --no-cache-dir -r requirements-images.txt
COPY pyproject.toml README.md LICENSE ./
COPY unblockd ./unblockd
COPY static ./static
COPY docs/reference.md ./docs/reference.md
RUN pip install --no-cache-dir --no-deps . && rm -rf build *.egg-info
# OpenShift pattern: runs as 1001, or any random UID it assigns (always in group 0), so group perms = owner perms.
# No /data/tickets here: TICKETS_DIR is the first board, so an empty one would become the default "Tickets" board.
RUN mkdir -p /data /projects && chown -R 1001:0 /app /data /projects && chmod -R g=u /app /data /projects
USER 1001
ENV UNBLOCKD_ROOT=/projects TICKETS_DIR=/data/tickets UNBLOCKD_SYSTEM_DB=/data/system.db HOST=0.0.0.0 PORT=8787 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8787 8788
# The board's port (PORT). The MCP service shares this image and disables it in compose.yaml.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s CMD ["python", "-c", "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/healthz' % os.environ['PORT'], timeout=3)"]
# Board by default. Shared MCP server (compose runs it): python -m unblockd.mcp_server --http  (:8788/mcp)
# MCP over stdio: docker run -i --rm -v <projects folder>:/projects unblockd python -m unblockd.mcp_server
CMD ["python", "-m", "unblockd.web"]
