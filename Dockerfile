FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

# Runs as the owner of the music folder (see docker-entrypoint.sh), or as `user:` in docker-compose.
COPY docker-entrypoint.sh /usr/local/bin/
ENV PATH="/app/.venv/bin:$PATH" JADE_DATA_DIR=/data JADE_MUSIC_DIR=/music JADE_SLSKD_DOWNLOADS_DIR=/downloads
EXPOSE 8484
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8484/api/v1/health')"
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["jade-server"]
