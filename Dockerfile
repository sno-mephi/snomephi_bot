FROM ghcr.io/astral-sh/uv:0.11.20@sha256:eaa5f1a3305307aaf9e67fe2bbba1d85ebbb2d8a63bce23af21797bfafbe0f8b AS uv
FROM python:3.12-slim AS dependencies
WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache --no-python-downloads

FROM python:3.12-slim
WORKDIR /app
COPY --from=dependencies /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
# /data is the only writable mount on the running bot.
ENV SQLITE_TMPDIR=/data
COPY main.py .
COPY sno ./sno
RUN chmod -R a+rX main.py sno
CMD ["python", "-B", "-u", "main.py"]
