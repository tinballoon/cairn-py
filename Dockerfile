# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
# cairn-py: the REST API and the MCP server in one image.
#   docker build -t cairn-py .
#   docker run -e NATMS_DSN=postgresql://... -p 8000:8000 cairn-py                 # REST API
#   docker run -e NATMS_DSN=postgresql://... -p 8001:8001 --no-healthcheck cairn-py natms-mcp --http --host 0.0.0.0
#     (the image's HEALTHCHECK asks natms-api's port, 8000; compose's mcp service checks 8001)
#   docker run -i -e NATMS_DSN=postgresql://... cairn-py natms-mcp                 # MCP over stdio
# Two stages on one base, pinned by digest. The first builds natms's wheel from the hashed
# build lock, wheels only, with no index; the second installs requirements.lock, hashed and
# wheels only, then that wheel alone, so no build tool ships. The command in a lock's header
# keeps the pins the lock holds: to move one, run it with --upgrade-package NAME (--upgrade
# moves them all); tests/test_image_lock.py holds all of this. To move the base, change both
# FROM lines.
FROM python:3.12.16-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
WORKDIR /build
COPY requirements-build.lock ./
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements-build.lock
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
RUN pip wheel --no-deps --no-build-isolation --no-index -w /wheels .

FROM python:3.12.16-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
LABEL org.opencontainers.image.title="cairn-py" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/tinballoon/cairn-py"
RUN useradd --create-home --uid 1000 natms
WORKDIR /app
COPY requirements.lock LICENSE NOTICE ./
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.lock
COPY --from=build /wheels/cairn_py-0.1.0-py3-none-any.whl /tmp/
RUN pip install --no-cache-dir --no-deps --no-index /tmp/cairn_py-0.1.0-py3-none-any.whl \
 && pip check \
 && rm /tmp/cairn_py-0.1.0-py3-none-any.whl \
 && chown -R natms:natms /app
USER natms
ENV NATMS_HOST=0.0.0.0 NATMS_PORT=8000 NATMS_MCP_HOST=0.0.0.0 NATMS_MCP_PORT=8001 PYTHONUNBUFFERED=1
EXPOSE 8000 8001
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health', timeout=4).status==200 else 1)"
CMD ["natms-api"]
