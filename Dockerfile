FROM python:3.12-slim
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" UV_CACHE_DIR=/tmp/uv-cache
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN pip install --no-cache-dir uv==0.13.12 && uv sync --locked --no-dev
RUN useradd --system --uid 10001 gujigi && mkdir -p /app/data /app/spool && chown -R gujigi:gujigi /app
USER gujigi
CMD ["gujigi", "bot"]
