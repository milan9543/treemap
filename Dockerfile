# treemap's server in a container: `docker compose up` (see docker-compose.yml).

# The server's pages (web/, Svelte), built into treemap/web_dist.
FROM node:22-slim AS web
WORKDIR /src
COPY web/package.json web/package-lock.json web/
RUN npm ci --prefix web
COPY web web
RUN npm --prefix web run build

FROM python:3.13-slim
# OpenCV's shared libraries
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md ./
COPY treemap treemap
COPY --from=web /src/treemap/web_dist treemap/web_dist
RUN uv sync --frozen --no-dev --no-editable

# The config, and data/ next to it (devices, maps, favourites): mount them, see
# docker-compose.yml.
ENV PATH=/opt/venv/bin:$PATH TREEMAP_CONFIG=/config/config.yaml PYTHONUNBUFFERED=1
EXPOSE 8765
CMD ["treemap", "-v", "serve"]
