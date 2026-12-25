# AI Project Factory — прод-образ (веб-дашборд + API: `factory web`).
# Данные фабрики (чекпоинты, гейты, проекты) живут в /data и монтируются volume'ом.
#
#   docker build -t ai-project-factory:local .
#   docker run --rm -p 8000:8000 -v factory-data:/data ai-project-factory:local
#
# Для реального LLM добавьте ключи окружением или --env-file .env.real
# (FACTORY_LLM_BACKEND=real, FACTORY_DEEPSEEK__API_KEY=... и т.д.).

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    FACTORY_ENV=prod \
    FACTORY_CHECKPOINT_DB_PATH=/data/checkpoints.sqlite3 \
    FACTORY_WORKDIR_ROOT=/data/projects \
    FACTORY_GATES_DIR=/data/gates

WORKDIR /app

# git нужен GitService: фабрика коммитит код сгенерированных проектов.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
# extra `postgres` (L74): в образе сразу есть драйвер, поэтому `docker compose up`
# поднимает фабрику с журналами в Postgres без ручной доустановки пакетов.
RUN pip install --no-cache-dir ".[postgres]"

# Непривилегированный пользователь + каталог данных, доступный ему на запись.
RUN useradd --create-home --shell /bin/bash factory \
    && mkdir -p /data \
    && chown -R factory:factory /data
USER factory

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"

CMD ["factory", "web", "--host", "0.0.0.0", "--port", "8000"]
