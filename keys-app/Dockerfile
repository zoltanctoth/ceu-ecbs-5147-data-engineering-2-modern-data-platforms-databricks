FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache

COPY . .

RUN useradd --system --uid 10001 app && mkdir /data && chown app /data
ENV DE2_DATA_DIR=/data
VOLUME ["/data"]
USER app
EXPOSE 8000

# No access log: the secrets travel in the URL and must never be logged.
CMD [".venv/bin/uvicorn", "app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
