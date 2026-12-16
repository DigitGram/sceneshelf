# syntax=docker/dockerfile:1
FROM docker.io/library/python:3.14-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM docker.io/library/python:3.14-slim
LABEL org.opencontainers.image.title="SceneShelf" \
      org.opencontainers.image.description="Keep a music scene release library complete, verified and sorted" \
      org.opencontainers.image.source="https://github.com/DigitGram/sceneshelf" \
      org.opencontainers.image.licenses="GPL-3.0-or-later"
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SCENESHELF_CONFIG=/config \
    SCENESHELF_PORT=7979 \
    PUID=1000 \
    PGID=1000 \
    UMASK=002
# fpcalc (Chromaprint) writes the acoustic fingerprint into music SRS files, like pyReScene.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libchromaprint-tools \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh && mkdir -p /config
# The commit the image is built from, shown in Settings > About (set by the GitHub workflow).
ARG SCENESHELF_COMMIT=""
ENV SCENESHELF_COMMIT=$SCENESHELF_COMMIT
VOLUME ["/config"]
EXPOSE 7979
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"SCENESHELF_PORT\",\"7979\")}/api/v1/health', timeout=4)" || exit 1
ENTRYPOINT ["/entrypoint.sh"]
CMD ["sceneshelf"]
