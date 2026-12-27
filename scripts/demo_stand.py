"""Демо-стенд фабрики на этой машине: дашборд с mock-LLM и без ключей владельца (L102).

Зачем: `api/index.py` — тот же демо-профиль, но для serverless-хостинга. Здесь то же самое
для локального запуска и публикации через туннель: сервер слушает loopback, а наружу его
отдаёт `ngrok http 8000` (или любой другой туннель).

Демо-профиль — это не «настройки по умолчанию»: скрипт **выбрасывает из окружения все
переменные `FACTORY_*`**, пришедшие от владельца, и уводит рабочий каталог в `/tmp`, чтобы
`Settings` не прочитал `.env` из репозитория. Поэтому на стенде нет ни одного ключа (LLM,
Stripe, Telegram, хостингов), а данные прогонов живут в `/tmp/factory-demo` и никуда не
уезжают.

Запуск:

    python3 scripts/demo_stand.py                 # 127.0.0.1:8000
    python3 scripts/demo_stand.py --port 8123     # другой порт
    ngrok http 8000                               # если нужен публичный адрес

Границы: mock-LLM показывает интерфейс, маршруты и «театр шагов», но продукт не строит —
для настоящего прогона нужны ключ модели и решения гейтов человеком.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO_ROOT = Path("/tmp/factory-demo")

# Всё, что приходит от владельца, на стенде лишнее: ключи, пути, флаги.
OWNER_PREFIX = "FACTORY_"


def demo_env(base: dict[str, str]) -> dict[str, str]:
    """Окружение без переменных владельца: `FACTORY_*` выброшены, остальное остаётся.

    Возвращает новый словарь — исходное окружение процесса не меняется, поэтому функцию
    можно проверять тестом и вызывать где угодно.
    """
    return {key: value for key, value in base.items() if not key.startswith(OWNER_PREFIX)}


def prepare() -> None:
    """Выкинуть ключи владельца, уйти из репозитория и включить демо-профиль.

    Порядок важен: сначала чистое окружение и чужой cwd (иначе `Settings` прочитает `.env`),
    и только потом импорт `api.index` — он выставит демо-профиль через `setdefault`.
    """
    for key in [k for k in os.environ if k.startswith(OWNER_PREFIX)]:
        os.environ.pop(key, None)
    DEMO_ROOT.mkdir(parents=True, exist_ok=True)
    os.chdir(DEMO_ROOT)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def build_app() -> object:
    """Приложение фабрики в демо-профиле (тот же объект, что отдаёт serverless-точка)."""
    prepare()
    import importlib

    module = importlib.import_module("api.index")
    return module.app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Демо-стенд AI Project Factory (mock-LLM)")
    parser.add_argument("--host", default="127.0.0.1", help="Адрес прослушивания (loopback)")
    parser.add_argument("--port", type=int, default=8000, help="Порт (по умолчанию 8000)")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Только проверить сборку приложения и напечатать профиль (без сервера)",
    )
    args = parser.parse_args(argv)

    app = build_app()
    if args.check:
        from factory.config import get_settings

        settings = get_settings()
        routes = len([r for r in app.routes if getattr(r, "path", "")])  # type: ignore[attr-defined]
        print(
            f"ok: env={settings.env} backend={settings.llm_backend} "
            f"auto_approve={settings.auto_approve_gates} routes={routes} "
            f"root={settings.workdir_root}"
        )
        return 0

    import uvicorn

    print(f"demo stand: http://{args.host}:{args.port} (mock-LLM, no owner keys)")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
