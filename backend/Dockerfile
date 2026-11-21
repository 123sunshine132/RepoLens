FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /data/repos

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
ARG UV_INDEX_URL=""
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ -n "$UV_INDEX_URL" ]; then \
        UV_DEFAULT_INDEX="$UV_INDEX_URL" UV_HTTP_TIMEOUT=120 uv sync --frozen --no-dev; \
    else \
        UV_HTTP_TIMEOUT=120 uv sync --frozen --no-dev; \
    fi
ENV PATH="/app/.venv/bin:$PATH" TIKTOKEN_CACHE_DIR=/opt/tiktoken
COPY assets/tiktoken /opt/tiktoken
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

COPY . .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
