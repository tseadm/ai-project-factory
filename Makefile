# AI Project Factory — повседневные команды одной строкой.
#
#   make install-dev   # venv + зависимости (pytest, ruff)
#   make lint          # ruff check src tests
#   make test          # все тесты (PYTHONPATH не нужен: он в pyproject)
#   make smoke         # дымовой прогон графа в mock-режиме на изолированных данных
#
# Интерпретатор можно переопределить: make test PYTHON=python3.12

PYTHON ?= python
PIP := $(PYTHON) -m pip
RUFF := $(PYTHON) -m ruff
PORT ?= 8000
WORKERS ?= 1

.DEFAULT_GOAL := help

.PHONY: help install install-dev install-check lint lint-fix test smoke demo web worker \
	docker-build docker-run compose-up compose-down clean

help: ## Список целей
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN{FS=":.*?## "}{printf "  %-14s %s\n", $$1, $$2}'

install: ## Установить пакет в текущее окружение (без dev-зависимостей)
	$(PIP) install -e .

install-dev: ## Установить пакет и dev-зависимости (pytest, ruff)
	$(PIP) install -e ".[dev]"

install-check: ## Проверить, что пакет установлен (иначе `factory` не найдётся)
	@$(PYTHON) -c "import factory" 2>/dev/null \
		|| { echo "Пакет не установлен — выполните: make install-dev"; exit 1; }

lint: ## Проверить код ruff-ом (линия CI)
	$(RUFF) check src tests

lint-fix: ## Починить авто-исправимые замечания ruff
	$(RUFF) check --fix src tests

test: ## Все тесты (pythonpath=["src"] задан в pyproject.toml)
	$(PYTHON) -m pytest -q

smoke: install-check ## Дымовой прогон всего графа в mock-режиме на изолированных данных (.smoke/)
	FACTORY_AUTO_APPROVE_GATES=true \
	FACTORY_LLM_BACKEND=mock \
	FACTORY_REALITY_LIVE_SEARCH=false \
	FACTORY_WORKDIR_ROOT=$(CURDIR)/.smoke/projects \
	FACTORY_GATES_DIR=$(CURDIR)/.smoke/gates \
	FACTORY_CHECKPOINT_DB_PATH=$(CURDIR)/.smoke/checkpoints.sqlite3 \
	$(PYTHON) -m factory.cli demo

demo: install-check ## Демо-прогон на ваших данных и вашем .env (LLM как настроено)
	FACTORY_AUTO_APPROVE_GATES=true $(PYTHON) -m factory.cli demo

web: install-check ## Веб-дашборд на http://127.0.0.1:$(PORT)
	$(PYTHON) -m factory.cli web --host 127.0.0.1 --port $(PORT)

worker: install-check ## Воркер очереди забегов: $(WORKERS) забегов сразу (нужен FACTORY_DATABASE_URL, L75)
	$(PYTHON) -m factory.cli worker --workers $(WORKERS)

docker-build: ## Собрать образ фабрики
	docker build -t ai-project-factory:local .

docker-run: ## Запустить дашборд в контейнере на $(PORT) (данные в volume factory-data)
	docker run --rm -p $(PORT):8000 -v factory-data:/data ai-project-factory:local

compose-up: ## Публичный инстанс: фабрика + Postgres (журналы общие, L74)
	FACTORY_PORT=$(PORT) docker compose up -d --build

compose-down: ## Остановить публичный инстанс (данные остаются в volume'ах)
	docker compose down

clean: ## Убрать кэши и дымовые данные
	rm -rf .smoke .pytest_cache .ruff_cache
