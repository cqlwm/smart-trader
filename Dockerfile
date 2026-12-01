# 前端构建阶段: 产出自包含的 web/dist
FROM node:24-bookworm-slim AS web-builder

WORKDIR /web

COPY web/package.json web/package-lock.json ./
RUN npm ci

COPY web/ ./
RUN npm run build

FROM python:3.14.2-bookworm

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    make \
    bash \
    build-essential \
    wget \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /usr/local/app

# Install uv
RUN pip install --no-cache-dir uv

# Copy dependency files
COPY pyproject.toml uv.lock ./

# Create virtual environment and install dependencies
ENV UV_LINK_MODE=copy
RUN uv sync --frozen --no-install-project --no-cache 

# Copy source code
COPY . .

# 前端产物由构建阶段提供, 运行时由 run.py 同端口托管
COPY --from=web-builder /web/dist ./web/dist

CMD ["uv", "run", "python", "run.py"]
