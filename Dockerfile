FROM ghcr.io/astral-sh/uv:0.10.9 AS uv

FROM python:3.12.16-slim-trixie AS base
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini \
    && rm -rf /var/lib/apt/lists/*
# Deno keeps a small cache. The data folder is the only place that is always writable.
ENV DENO_DIR=/data/deno \
    PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1
RUN useradd --uid 10001 --create-home app \
    && install -d -o app -g app /data
WORKDIR /app

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

# Only built on request: docker build --target test .
FROM build AS test
RUN uv sync --locked --no-install-project
COPY app app
COPY tests tests
USER app
RUN ffmpeg -version && ffprobe -version \
    && pytest -p no:cacheprovider --require-media

FROM base AS final
COPY --from=build /app/.venv .venv
COPY app app
USER app
EXPOSE 8000
ENTRYPOINT ["tini", "--"]
# Docker usually kills a container 10 seconds after asking it to stop. Without the timeout, one slow
# file download would use them up, and the running job would not be stopped cleanly.
CMD ["uvicorn", "app.main:build", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--timeout-graceful-shutdown", "3"]
