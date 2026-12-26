"""Воркер очереди забегов (L75): берёт забег из общей таблицы и выполняет его.

Пока очередь выключена (`FACTORY_DATABASE_URL` не задан), воркер не нужен:
забег поднимает веб-процесс потоком. Как только база задана, забеги ставит
в очередь веб (`POST /api/threads/run-async`), а выполняют их воркеры —
сколько воркеров, столько параллельных забегов.

Правило слота: забег, остановленный на гейте, паркуется (`waiting_gate`) и
слот освобождает. Решение гейта возвращает забег в `queued` (`requeue`),
и его возьмёт любой свободный воркер.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from datetime import UTC, datetime
from typing import Any

from factory.config import get_settings, get_tenant_settings
from factory.graph.builder import create_factory_graph
from factory.services import jobs, run_queue, run_trace

logger = logging.getLogger("factory.worker")

# Поля состояния, в которых граф оставляет открытый гейт (человек решает).
GATE_KEYS: tuple[str, ...] = (
    "idea_gate_id",
    "hosting_upgrade_gate_id",
    "kill_continue_gate_id",
)


def default_worker_name() -> str:
    """Имя воркера по умолчанию: хост и pid — видно, кто держит слот."""
    try:
        host = socket.gethostname() or "worker"
    except OSError:
        host = "worker"
    return f"{host}-{os.getpid()}"


def _gate_of(state: dict[str, Any]) -> str:
    """Открытый гейт потока (или пусто, если граф дошёл до конца)."""
    for key in GATE_KEYS:
        value = str((state or {}).get(key) or "").strip()
        if value:
            return value
    return ""


def _settings_for(tenant: str) -> Any:
    return get_tenant_settings(tenant) if tenant else get_settings()


def _trusted(settings: Any) -> Any:
    """Копия настроек с доверенным профилем гейтов (как в `quickstart` L69)."""
    try:
        return settings.model_copy(update={"trusted_gates": True})
    except Exception:  # noqa: BLE001 — шим без model_copy: политика просто выключена
        return settings


def _seconds_since(value: Any) -> float:
    """Сколько секунд прошло с ISO-момента (постановки в очередь). Мусор -> 0."""
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - moment).total_seconds())


def execute(run: run_queue.Run, *, settings: Any = None) -> dict[str, Any]:
    """Выполнить забег из очереди. Возвращает краткий итог (без payload).

    `mode="quickstart"` повторяет путь кнопки «собрать»: забег, авто-деплой,
    живой превью и секундомер TTFV (L69, L73). Обычный забег — просто граф.
    """
    payload = dict(run.payload or {})
    mode = str(payload.get("mode") or "run")
    tenant = str(run.tenant or "")
    initial = payload.get("initial") if isinstance(payload.get("initial"), dict) else None
    if mode == "quickstart":
        return _execute_quickstart(run, payload, tenant, initial, settings)

    g = create_factory_graph(tenant, settings)
    # L76: «театр шагов» — воркер пишет шаги забега в общий журнал, чтобы SPA
    # в веб-процессе показала ленту узлов, хотя граф исполняет другой процесс.
    with run_trace.watch(
        settings if settings is not None else _settings_for(tenant),
        run_id=run.run_id, thread_id=run.thread_id,
    ) as on_step:
        try:
            out = g.run(run.thread_id, initial=initial or None, on_step=on_step) or {}
            return {
                "thread_id": run.thread_id,
                "phase": str(out.get("phase") or ""),
                "gate_id": _gate_of(out),
            }
        finally:
            g.close()


def _execute_quickstart(
    run: run_queue.Run,
    payload: dict[str, Any],
    tenant: str,
    initial: dict[str, Any] | None,
    settings: Any,
) -> dict[str, Any]:
    """Забег быстрого старта в воркере: граф -> авто-деплой -> превью -> TTFV."""
    from factory.services import first_paint, product_metrics
    from factory.services import quickstart as qs

    base = settings if settings is not None else _settings_for(tenant)
    trusted = _trusted(base)
    g = create_factory_graph(tenant, trusted)
    with run_trace.watch(trusted, run_id=run.run_id, thread_id=run.thread_id) as on_step:

        def live_step(node: str, update: Any) -> None:
            """L87: шаг идёт и в журнал, и в живой черновик превью."""
            on_step(node, update)
            first_paint.record_step(trusted.workdir_root, run.thread_id, node, update)

        try:
            out = g.run(run.thread_id, initial=initial or None, on_step=live_step) or {}
            deploy = qs.auto_deploy(trusted, run.thread_id, out)
            entry = qs.preview_entry(trusted.workdir_root, run.thread_id)
            if entry:
                # L86: настоящий продукт собран — обещание-черновик снимаем.
                first_paint.retire_draft(trusted.workdir_root, run.thread_id)
                # Секундомер TTFV идёт от постановки в очередь: забег ждал в ней
                # вместе с остальными, и честное время «нажал → увидел» включает это.
                product_metrics.record_preview_ready(
                    trusted,
                    run.thread_id,
                    _seconds_since(payload.get("enqueued_at")),
                    account=tenant,
                )
            return {
                "thread_id": run.thread_id,
                "phase": str(out.get("phase") or ""),
                "gate_id": _gate_of(out),
                "preview_url": qs.preview_url(run.thread_id),
                "preview_entry": entry,
                "deploy": deploy,
            }
        finally:
            g.close()


def _webhook(run: run_queue.Run, outcome: dict[str, Any]) -> str:
    """Доставить вебхук забега, если его заказали при постановке в очередь."""
    url = str((run.payload or {}).get("webhook_url") or "").strip()
    if not url:
        return ""
    body = dict(outcome)
    body.setdefault("job_id", run.run_id)
    body.setdefault("thread_id", run.thread_id)
    status = jobs.deliver_webhook(url, body)
    logger.info("Вебхук забега %s: %s", run.run_id, status)
    return status


def work_once(worker_name: str) -> dict[str, Any] | None:
    """Взять один забег и выполнить его. `None` — очередь пуста."""
    run = run_queue.claim(worker_name)
    if run is None:
        return None
    logger.info("Забег %s (поток %s) взят воркером %s", run.run_id, run.thread_id, worker_name)
    try:
        outcome = execute(run)
    except Exception as exc:  # noqa: BLE001 — ошибка забега не должна ронять воркер
        logger.exception("Забег %s упал", run.run_id)
        detail = str(exc)[:1000]
        run_queue.finish(run.run_id, status=run_queue.ERROR, error=detail)
        result: dict[str, Any] = {
            "run_id": run.run_id,
            "thread_id": run.thread_id,
            "status": run_queue.ERROR,
            "error": detail,
        }
        _webhook(run, result)
        return result

    gate = str(outcome.get("gate_id") or "")
    if gate:
        # Гейт — это ожидание человека. Слот освобождается: воркер берёт
        # следующий забег, а этот вернётся в очередь после решения гейта.
        run_queue.park(run.run_id, gate_id=gate)
        logger.info("Забег %s ждёт гейта %s — слот свободен", run.run_id, gate)
        status = run_queue.WAITING_GATE
    else:
        run_queue.finish(run.run_id, status=run_queue.DONE)
        status = run_queue.DONE

    result = {
        "run_id": run.run_id,
        "thread_id": run.thread_id,
        "status": status,
        "gate_id": gate,
        "phase": str(outcome.get("phase") or ""),
    }
    if outcome.get("preview_url"):
        result["preview_url"] = outcome["preview_url"]
    _webhook(run, result)
    return result


def _loop(
    worker_name: str,
    poll: float,
    once: bool,
    drain: bool,
    stop: threading.Event | None,
    sink: list[dict[str, Any]],
    lock: threading.Lock,
) -> None:
    """Цикл одного воркера: взять забег, выполнить, освободить слот."""
    while not (stop is not None and stop.is_set()):
        try:
            outcome = work_once(worker_name)
        except Exception:  # noqa: BLE001 — база мигнула: воркер обязан жить
            logger.exception("Воркер %s: ошибка опроса очереди", worker_name)
            outcome = None
        if outcome is not None:
            with lock:
                sink.append(outcome)
            if once:
                return
            continue
        if once or drain:
            return
        if stop is not None:
            stop.wait(max(0.05, poll))
        else:
            time.sleep(max(0.05, poll))


def serve(
    *,
    workers: int = 1,
    name: str = "",
    poll: float = 2.0,
    once: bool = False,
    drain: bool = False,
    stop: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """Поднять N воркеров: сколько воркеров — столько параллельных забегов.

    `once` — взять не больше одного забега и выйти, `drain` — работать, пока
    очередь не опустеет. Без них цикл бесконечный (так его запускает сервис).
    """
    count = max(1, int(workers or 1))
    base = str(name or "").strip() or default_worker_name()
    sink: list[dict[str, Any]] = []
    lock = threading.Lock()
    if count == 1:
        _loop(base, poll, once, drain, stop, sink, lock)
        return sink

    threads: list[threading.Thread] = []
    for index in range(count):
        worker_name = f"{base}-{index + 1}"
        thread = threading.Thread(
            target=_loop,
            args=(worker_name, poll, once, drain, stop, sink, lock),
            name=f"factory-worker-{worker_name}",
            daemon=True,
        )
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join()
    return sink
