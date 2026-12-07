FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --group docs --no-install-project

COPY README.md mkdocs.yml ./
COPY docs ./docs
COPY app ./app
COPY scripts ./scripts
COPY static ./static
COPY skills ./skills
COPY skills ./skills_seed

RUN uv sync --frozen --no-dev --group docs \
    && .venv/bin/mkdocs build --strict -d /app/docs_site \
    && mkdir -p /app/data /app/skills

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD [".venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]

CMD [".venv/bin/python", "scripts/docker_entrypoint.py"]
