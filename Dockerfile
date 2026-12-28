FROM python:3.12-slim AS base
WORKDIR /app
# Without UV_NO_CACHE every package stays in the image twice: in the venv and in /root/.cache/uv.
ENV UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"
RUN pip install --no-cache-dir uv
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY apps/__init__.py ./apps/__init__.py
COPY apps/api ./apps/api
COPY apps/worker ./apps/worker
RUN uv sync --locked --no-dev
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=6 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1
CMD ["uvicorn", "apps.api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]

FROM base AS production
RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 libgl1 libgomp1 && rm -rf /var/lib/apt/lists/*
RUN uv sync --locked --extra docling --extra web --extra tokens --no-dev
# Keep the tokenizer in the image, so chunk sizes in tokens need no download at run time.
ENV TIKTOKEN_CACHE_DIR=/app/tiktoken
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

FROM production AS enterprise
RUN uv pip install --python /app/.venv/bin/python --no-cache "psycopg[binary]>=3.2,<4" "redis>=5.2,<6"
