"""CLI фабрики (Typer).

Команды:
  factory run         — запустить новый поток (идея -> ... -> отчёт)
  factory resume      — продолжить остановленный поток (после решения гейта)
  factory status      — показать состояние потока/гейтов
  factory leads       — проспектинг: лиды, письма и журнал отправок
  factory gate list   — список гейтов
  factory gate decide — принять решение по гейту (approve/reject)
  factory publish     — последняя миля: одобренные черновики уходят в свет
  factory storage     — чекпоинт-БД: отчёт по потокам, бэкап, сжатие
  factory demo        — полный прогон с auto-approve (только dev/demo)
  factory listen      — интерактивная команда-гейт (ввод решения в консоли)
  factory signals     — собрать реальные сигналы трендов (HackerNews/GitHub)
  factory deploy      — деплой проекта на free-tier хостинг (dry-run без токена)
  factory dce-check   — приёмка макета проекта гейтами DCE (ручной прогон)
  factory browser-check — браузерный визуальный цикл: скриншот → дифф → находка (L94)
  factory live        — живое окружение продукта: dev-сервер, live reload, git-цикл (L95)
  factory complexity  — сложность продукта: модули, связи между ними, e2e (L54)
  factory promo       — промо-ролик продукта через aicon: канал, рендер, очередь (L55)
  factory product-metrics — продуктовые метрики: TTFV, retention, win rate, оплата (L73)
  factory worker      — воркер очереди забегов: сколько воркеров — столько забегов (L75)
  factory infra pool  — пул готовых доступов продукту: «всё включено» без токенов (L77)
  factory mail-test   — живая проверка почтового ящика (порт + тестовое письмо)
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from factory.config import get_settings
from factory.domain.browser import BrowserReport
from factory.domain.design_contract import DceReport
from factory.domain.gate import GateStatus, GateType
from factory.graph.builder import FactoryGraph, create_factory_graph
from factory.logging_setup import setup_logging
from factory.services.permissions import (
    HUMAN_ESCALATION_TTL_DAYS,
    ORPHAN_GATE_DAYS,
    STALE_PENDING_DAYS,
)
from factory.services.release import release_line
from factory.services.storage import (
    backup_checkpoints,
    list_backups,
    storage_report,
    vacuum_checkpoints,
)
from factory.services.video_promo import PromoProfile

app = typer.Typer(help="AI Project Factory — мультиагентная фабрика цифровых продуктов.")
gate_app = typer.Typer(help="Гейты (human-in-the-loop).")
app.add_typer(gate_app, name="gate")
storage_app = typer.Typer(help="Хранилище чекпоинтов: отчёт, бэкап, сжатие.")
app.add_typer(storage_app, name="storage")
account_app = typer.Typer(help="Аккаунты, ключи и кредиты забегов (L63).")
app.add_typer(account_app, name="account")
referral_app = typer.Typer(help="Реферальная петля: приглашения и бесплатные забеги (L65).")
app.add_typer(referral_app, name="referral")
infra_app = typer.Typer(help="Инфраструктура продуктов-приложений: БД и ключи (L72/L77).")
app.add_typer(infra_app, name="infra")
infra_pool_app = typer.Typer(
    help="Пул готовых доступов, которые фабрика выдаёт продукту с первой минуты (L77)."
)
infra_app.add_typer(infra_pool_app, name="pool")
github_app = typer.Typer(help="GitHub sync продукта: репозиторий и push (L90).")
app.add_typer(github_app, name="github")
domain_app = typer.Typer(help="Свой домен продукта: привязка и DNS-записи (L90).")
app.add_typer(domain_app, name="domain")

console = Console()


def _log() -> None:
    setup_logging("INFO")


def _graph() -> FactoryGraph:
    _log()
    return create_factory_graph()


MAX_IDEA_CHARS = 2000


def _remix_idea_from(project_id: str) -> str:
    """Идея для режима «хочу такой же»: текст с витрины релиза (L60).

    Берём ровно то, что человек увидел на `/p/<id>`: название и одну строку.
    Ремейк возможен только с релиза, который в свете: чужой черновик по этому
    пути не читается.
    """
    from factory.services import showcase

    pid = str(project_id or "").strip()
    if not showcase.valid_project_id(pid):
        console.print(f"[red]Недопустимый id релиза для --remix: {pid}[/red]")
        raise typer.Exit(code=1)
    card = showcase.read_card(Path(get_settings().workdir_root) / pid[:32])
    if card is None or not showcase.is_public(card):
        console.print(
            f"[red]Релиз {pid} не в свете — ремейк брать не с чего.[/red]"
        )
        raise typer.Exit(code=1)
    return showcase.remix_idea(card)


def _user_idea_from(idea: str = "", idea_file: str = "") -> str:
    """Идея владельца из `--idea` или `--idea-file` (L58).

    Два режима работы фабрики: ИИ ищет идею сам (пусто) или владелец приносит
    свою текстом — тогда скауты не вызываются, а фабрика строит ровно её.
    Ошибка ввода — выход с кодом 1: молча строить не ту идею нельзя.
    """
    text = " ".join(str(idea or "").split())
    path = str(idea_file or "").strip()
    if text and path:
        console.print("[red]Выберите одно: --idea или --idea-file.[/red]")
        raise typer.Exit(code=1)
    if path:
        file_path = Path(path).expanduser()
        if not file_path.is_file():
            console.print(f"[red]Файл с идеей не найден: {path}[/red]")
            raise typer.Exit(code=1)
        try:
            text = " ".join(file_path.read_text(encoding="utf-8").split())
        except (OSError, UnicodeDecodeError) as exc:
            console.print(f"[red]Файл с идеей не прочитан: {exc}[/red]")
            raise typer.Exit(code=1) from exc
    if not text:
        return ""
    if len(text) > MAX_IDEA_CHARS:
        console.print(
            f"[yellow]Идея обрезана до {MAX_IDEA_CHARS} символов "
            f"(было {len(text)}).[/yellow]"
        )
        text = text[:MAX_IDEA_CHARS].strip()
    return text


# ------------------------------------------------------------------ run

@app.command()
def run(
    thread_id: str = typer.Option(
        "default", "--thread", "-t", help="ID потока (thread) для чекпоинтов"
    ),
    brief: str = typer.Option("", "--brief", "-b", help="Бриф для Idea Scout"),
    idea: str = typer.Option(
        "", "--idea", help="Своя идея продукта: фабрика строит её, скауты не вызываются (L58)"
    ),
    idea_file: str = typer.Option(
        "", "--idea-file", help="Файл с описанием своей идеи (то же, что --idea)"
    ),
    remix: str = typer.Option(
        "", "--remix", help="ID релиза на витрине: строим «такой же» продукт (L60)"
    ),
) -> None:
    """Запустить новый поток: ideation -> ... -> release -> reporting."""
    if remix and (idea or idea_file):
        console.print("[red]Выберите одно: --remix или --idea/--idea-file.[/red]")
        raise typer.Exit(code=1)
    remix_of = str(remix or "").strip()
    user_idea = _remix_idea_from(remix_of) if remix_of else _user_idea_from(idea, idea_file)
    g = _graph()
    try:
        console.print(
            f"[bold]Запуск потока [cyan]{thread_id}[/cyan] "
            f"(backend={g.settings.llm_backend})[/bold]"
        )
        if remix_of:
            console.print(
                f"[bold]Режим: ремейк релиза [cyan]{remix_of}[/cyan][/bold] — "
                f"{user_idea[:160]}"
            )
        elif user_idea:
            console.print(f"[bold]Режим: своя идея[/bold] — {user_idea[:160]}")
        source = f"remix:{remix_of}" if remix_of else ("owner" if user_idea else "ai")
        out = g.run(
            thread_id,
            initial={
                "project_id": thread_id,
                "thread_id": thread_id,
                "brief": brief,
                "user_idea": user_idea,
                "remix_of": remix_of,
                "idea_source": source,
            },
        )
        _print_state(out)
        if out.get("idea_gate_id"):
            console.print(
                "\n[yellow]⏳ Гейт идеи создан. Решение: `factory gate list` / "
                "`factory gate decide`[/yellow]"
            )
        _print_release_stop(out)
    finally:
        g.close()


# ------------------------------------------------------------------ resume

@app.command()
def resume(
    thread_id: str = typer.Option("default", "--thread", "-t"),
) -> None:
    """Продолжить остановленный поток (после решения гейта)."""
    g = _graph()
    try:
        out = g.run(thread_id)
        _print_state(out)
        _print_blocked_gate(g, out)
        _print_release_stop(out)
    finally:
        g.close()


# ------------------------------------------------------------------ status

@app.command()
def status(
    thread_id: str = typer.Option("default", "--thread", "-t"),
) -> None:
    """Показать состояние потока и открытые гейты."""
    g = _graph()
    try:
        st = g.get_state(thread_id)
        if not st:
            console.print("[red]Поток не найден (нет чекпоинтов).[/red]")
            return
        _print_state(st)
        _print_gates(g)
    finally:
        g.close()


# ------------------------------------------------------------------ leads

@app.command()
def leads(
    thread_id: str = typer.Option("default", "--thread", "-t", help="ID потока"),
    json_out: bool = typer.Option(False, "--json", help="Сырой JSON вместо таблиц"),
) -> None:
    """Проспектинг потока: лиды, черновики писем, журнал отправок и unlocks гейта."""
    g = _graph()
    try:
        st = g.get_state(thread_id)
        if not st:
            console.print("[red]Поток не найден (нет чекпоинтов).[/red]")
            return
        found = st.get("leads") or []
        drafts = st.get("outreach_draft") or {}
        sent = st.get("outreach_log") or []
        if json_out:
            console.print_json(json.dumps(
                {
                    "thread_id": thread_id,
                    "leads": found,
                    "outreach_draft": drafts,
                    "outreach_log": sent,
                },
                ensure_ascii=False,
                default=str,
            ))
            return
        if not found:
            console.print(
                "[yellow]Лидов нет. Включите FACTORY_OUTREACH_ENABLED=true "
                "и прогоните поток заново.[/yellow]"
            )
            return
        table = Table(title=f"Лиды потока {thread_id}")
        table.add_column("ID")
        table.add_column("Предприятие")
        table.add_column("Город")
        table.add_column("Канал")
        table.add_column("Контакт")
        table.add_column("Письмо")
        for lead in found:
            lead_id = str(lead.get("lead_id", ""))
            email = str(lead.get("email", ""))
            channel = _channel_of(lead)
            table.add_row(
                lead_id,
                str(lead.get("name", ""))[:32],
                str(lead.get("city", ""))[:16],
                channel,
                (email or str(lead.get("phone") or lead.get("website") or "—"))[:30],
                (str(drafts.get(lead_id, {}).get("subject", ""))[:32] or "—")
                if lead_id in drafts
                else "[dim]не готовится[/dim]",
            )
        console.print(table)
        if sent:
            log_table = Table(title="Журнал отправок")
            log_table.add_column("Лид")
            log_table.add_column("Статус")
            log_table.add_column("Кому")
            log_table.add_column("Причина")
            for item in sent:
                log_table.add_row(
                    str(item.get("lead", item.get("lead_id", "")))[:24],
                    str(item.get("status", "")),
                    str(item.get("to", ""))[:28],
                    str(item.get("reason", "") or item.get("external_id", ""))[:40],
                )
            console.print(log_table)
        for gate in g.gates.list_gates(project_id=str(st.get("project_id") or "")):
            allowed = [u for u in gate.unlocks if u.startswith("send_to_customer:")]
            if gate.status.value != "pending" or not allowed:
                continue
            console.print(
                f"\n[bold]Гейт {gate.gate_id}[/bold]: {gate.description}\n"
                f"  одобрение разрешит письма {len(allowed)} адресатам → "
                f"factory gate decide {gate.gate_id} --approve && factory resume"
            )
    finally:
        g.close()


# ------------------------------------------------------------------ gates

@gate_app.command("list")
def gate_list(project_id: str = typer.Option("", "--project", "-p")) -> None:
    """Список гейтов (все или по проекту)."""
    g = _graph()
    try:
        gates = g.gates.list_gates(project_id=project_id or None)
        if not gates:
            console.print("[yellow]Нет гейтов.[/yellow]")
            return
        table = Table(title="Гейты")
        table.add_column("ID")
        table.add_column("Тип")
        table.add_column("Проект")
        table.add_column("Статус")
        table.add_column("Описание")
        for gate in gates:
            table.add_row(
                gate.gate_id,
                gate.gate_type.value,
                gate.project_id[:12],
                gate.status.value,
                gate.description[:60],
            )
        console.print(table)
    finally:
        g.close()


@gate_app.command("decide")
def gate_decide(
    gate_id: str = typer.Argument(..., help="ID гейта"),
    approved: bool = typer.Option(True, "--approve/--reject", help="approve/reject"),
    comment: str = typer.Option("", "--comment", "-c"),
    publish: bool = typer.Option(
        True, "--publish/--no-publish",
        help="Сразу опубликовать одобренный черновик (гейт public_comm)",
    ),
) -> None:
    """Принять решение по гейту (human-in-the-loop).

    Для гейта публикации (`public_comm`) одобрение сразу выполняет последнюю
    милю: черновик уходит в свет без отдельного `factory resume` (L28).
    """
    g = _graph()
    try:
        gate = g.gates.load(gate_id)
        if not gate:
            console.print(f"[red]Гейт {gate_id} не найден.[/red]")
            raise typer.Exit(1)
        gate = g.gates.decide(gate_id, approved=approved, decided_by="cli-owner", comment=comment)
        console.print(f"[green]Гейт {gate_id} -> {gate.status.value}[/green]")
        if approved and publish and gate.gate_type == GateType.PUBLIC_COMMUNICATION:
            _print_publish_result(g.publish_from_gate(gate_id))
    finally:
        g.close()


@gate_app.command("compact")
def gate_compact(
    project_id: str = typer.Option("", "--project", "-p", help="Только этот проект"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Показать, что будет перенесено, и ничего не менять"
    ),
) -> None:
    """Схлопнуть дубли гейтов: один файл на (проект, тип), остальные — в archive/ (L22)."""
    g = _graph()
    try:
        report = g.gates.compact(project_id=project_id or None, dry_run=dry_run)
        verb = "будет перенесено" if dry_run else "перенесено"
        console.print(
            f"[green]Гейтов оставлено: {report['kept']}; {verb} в archive/: "
            f"{report['archived']} (решений сохранено в history: "
            f"{report['decisions_merged']})[/green]"
        )
        for gate_id in report["archived_ids"][:20]:
            console.print(f"  archive <- {gate_id}")
        if len(report["archived_ids"]) > 20:
            console.print(f"  … ещё {len(report['archived_ids']) - 20}")
    finally:
        g.close()


@gate_app.command("prune")
def gate_prune(
    project_id: str = typer.Option("", "--project", "-p", help="Только этот проект"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Показать, что будет перенесено, и ничего не менять"
    ),
    escalation_days: float = typer.Option(
        HUMAN_ESCALATION_TTL_DAYS, "--escalation-days",
        help="Сколько дней эскалация считается актуальной",
    ),
    pending_days: float = typer.Option(
        STALE_PENDING_DAYS, "--pending-days",
        help="Сколько дней ждёт решения обычный pending-гейт",
    ),
    orphan_days: float = typer.Option(
        ORPHAN_GATE_DAYS, "--orphan-days",
        help="Сколько дней гейт без каталога проекта считается сиротой",
    ),
) -> None:
    """Убрать в archive/ устаревшие pending-гейты прошлых потоков (L25)."""
    g = _graph()
    try:
        report = g.gates.archive_stale(
            project_id=project_id or None,
            dry_run=dry_run,
            escalation_days=escalation_days,
            pending_days=pending_days,
            orphan_days=orphan_days,
        )
        verb = "будет перенесено" if dry_run else "перенесено"
        console.print(
            f"[green]Актуальных pending-гейтов: {report['kept']}; {verb} в archive/: "
            f"{report['archived']}[/green]"
        )
        for gate_id in report["archived_ids"][:20]:
            console.print(f"  archive <- {gate_id} ({report['reasons'].get(gate_id, '')})")
        if len(report["archived_ids"]) > 20:
            console.print(f"  … ещё {len(report['archived_ids']) - 20}")
    finally:
        g.close()


# ------------------------------------------------------------------ publish

@app.command()
def publish(
    gate_id: str = typer.Option("", "--gate", "-g", help="Конкретный гейт публикации"),
    thread_id: str = typer.Option("", "--thread", "-t", help="ID потока (иначе из гейта)"),
    json_output: bool = typer.Option(False, "--json", help="Ответ в JSON"),
) -> None:
    """Последняя миля публикации: одобренные гейты -> черновики в свет (L28).

    Без `--gate` обходит все ОДОБРЕННЫЕ гейты `public_comm` и публикует то, что
    ещё не уходило (идемпотентно). Токенов нет — запись всё равно появится с
    `dry_run: true`: владелец видит, что одобрение дошло до публикации.
    """
    g = _graph()
    try:
        if gate_id:
            targets = [gate_id]
        else:
            targets = [
                gt.gate_id
                for gt in g.gates.list_gates(status=GateStatus.APPROVED)
                if gt.gate_type == GateType.PUBLIC_COMMUNICATION
            ]
        results = [g.publish_from_gate(gid, thread_id) for gid in targets]
        if json_output:
            print(json.dumps({"results": results}, ensure_ascii=False, default=str))
            ok = all(r.get("ok") for r in results)
            raise typer.Exit(0 if ok or not results else 1)
        if not results:
            console.print("[yellow]Одобренных гейтов публикации нет.[/yellow]")
        for result in results:
            _print_publish_result(result)
        failed = [r for r in results if not r.get("ok")]
        if failed:
            raise typer.Exit(1)
    finally:
        g.close()


def _print_publish_result(result: dict) -> None:
    """Печать результата публикации (одна запись из publish_from_gate)."""
    gate_id = result.get("gate_id") or "?"
    if not result.get("ok"):
        console.print(f"[red]Публикация {gate_id} не выполнена: {result.get('error', '')}[/red]")
        return
    if result.get("already"):
        console.print(f"[yellow]{gate_id}: уже опубликовано ранее — не дублируем[/yellow]")
        return
    for record in result.get("published") or []:
        platform = record.get("platform", "?")
        external_id = record.get("external_id") or ""
        mode = "dry-run" if record.get("dry_run") else "отправлено"
        console.print(
            f"[green]{gate_id}: {platform} — {mode}"
            f"{' (id ' + str(external_id) + ')' if external_id else ''}[/green]"
        )
    for record in result.get("outreach_log") or []:
        console.print(
            f"  письмо -> {record.get('lead_id', '?')}: {record.get('status', '?')}"
        )


# ------------------------------------------------------------------ storage

def _human_bytes(size: int) -> str:
    """Байты -> человекочитаемо (КБ/МБ), без внешних зависимостей."""
    value = float(size or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ГБ"


@storage_app.command("report")
def storage_report_cmd(
    top: int = typer.Option(10, "--top", "-n", help="Сколько потоков показать"),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Сколько весит чекпоинт-БД и какие потоки её раздувают (L31)."""
    settings = get_settings()
    report = storage_report(settings.checkpoint_db_path)
    if as_json:
        console.print_json(json.dumps(report.as_dict(), ensure_ascii=False))
        return
    if report.error:
        console.print(f"[red]{report.error}[/red]: {report.path}")
        return
    console.print(
        f"[bold]Чекпоинт-БД[/bold]: {_human_bytes(report.size_bytes)} "
        f"({report.size_bytes} байт), потоков {len(report.threads)}, "
        f"чекпоинтов {report.total_checkpoints}, записей {report.total_writes}"
    )
    table = Table("поток", "чекпоинтов", "записей", "вес")
    for item in report.threads[: max(1, top)]:
        table.add_row(
            item.thread_id, str(item.checkpoints), str(item.write_rows),
            _human_bytes(item.bytes),
        )
    if report.threads:
        console.print(table)
    backups = list_backups(settings.backup_dir)
    if backups:
        console.print(
            f"[dim]копий в {settings.backup_dir}: {len(backups)}, "
            f"свежая {backups[0].name}[/dim]"
        )
    else:
        console.print(
            f"[yellow]копий нет[/yellow] — `factory storage backup` (каталог "
            f"{settings.backup_dir})"
        )


@storage_app.command("backup")
def storage_backup_cmd(
    keep: int = typer.Option(
        -1, "--keep", help="Сколько копий держать (0 -> не удалять старые)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Онлайн-бэкап чекпоинт-БД (sqlite backup API) + ротация копий (L31)."""
    settings = get_settings()
    result = backup_checkpoints(
        settings.checkpoint_db_path,
        settings.backup_dir,
        keep=settings.checkpoint_backup_keep if keep < 0 else keep,
    )
    if as_json:
        console.print_json(json.dumps(result, ensure_ascii=False))
        return
    if not result.get("ok"):
        console.print(f"[red]Бэкап не выполнен:[/red] {result.get('error', '')}")
        raise typer.Exit(1)
    console.print(
        f"[green]Копия снята[/green]: {result['path']} "
        f"({_human_bytes(result.get('size_bytes', 0))})"
    )
    console.print(f"[dim]держим копий: {result.get('kept')} в {result['backup_dir']}[/dim]")
    for name in result.get("removed") or []:
        console.print(f"[dim]удалена старая копия: {name}[/dim]")


@storage_app.command("vacuum")
def storage_vacuum_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Сжать чекпоинт-БД (VACUUM). Занятая живым графом БД — честный отказ (L31)."""
    settings = get_settings()
    result = vacuum_checkpoints(settings.checkpoint_db_path)
    if as_json:
        console.print_json(json.dumps(result, ensure_ascii=False))
        return
    if not result.get("ok"):
        console.print(f"[yellow]{result.get('error', '')}[/yellow]")
        raise typer.Exit(1)
    console.print(
        f"[green]VACUUM[/green]: {_human_bytes(result['before_bytes'])} -> "
        f"{_human_bytes(result['after_bytes'])} "
        f"(освобождено {_human_bytes(result.get('saved_bytes', 0))})"
    )


# ------------------------------------------------------------------ demo

@account_app.command("list")
def account_list(
    json_out: bool = typer.Option(False, "--json", help="Печатать аккаунты как JSON"),
) -> None:
    """Аккаунты фабрики: e-mail, тенант, кредиты на забеги (L63)."""
    _log()
    from factory.services.accounts import AccountStore

    s = get_settings()
    rows = [a.as_public_dict() for a in AccountStore(s.accounts_path).list()]
    if json_out:
        console.print_json(json.dumps(rows, ensure_ascii=False))
        return
    if not rows:
        console.print(
            "[yellow]Аккаунтов нет.[/yellow] Включите FACTORY_ACCOUNTS_ENABLED=true и "
            "войдите через `factory web` → /login."
        )
        return
    table = Table(title="Аккаунты")
    table.add_column("Тенант")
    table.add_column("E-mail")
    table.add_column("Кредиты", justify="right")
    table.add_column("Ключ")
    table.add_column("Последний вход")
    for row in rows:
        table.add_row(
            row["slug"],
            row["email"],
            str(row["credits"]),
            row["key_hint"],
            row["last_login_at"] or "—",
        )
    console.print(table)


@account_app.command("grant")
def account_grant(
    email: str = typer.Argument(..., help="E-mail аккаунта"),
    credits: int = typer.Argument(..., help="Сколько забегов начислить"),
) -> None:
    """Начислить кредиты забегов (аккаунта нет — заводится на месте, L63)."""
    _log()
    from factory.services.accounts import AccountStore, valid_email

    if not valid_email(email):
        console.print("[red]Некорректный e-mail.[/red]")
        raise typer.Exit(code=2)
    store = AccountStore(get_settings().accounts_path)
    account = store.grant(email, credits)
    if account is None:
        console.print("[red]Не получилось начислить кредиты.[/red]")
        raise typer.Exit(code=1)
    console.print(
        f"[bold]{account.email}[/bold] ({account.slug}): кредитов на забеги "
        f"{account.credits}"
    )


@account_app.command("rotate")
def account_rotate(email: str = typer.Argument(..., help="E-mail аккаунта")) -> None:
    """Перевыпустить tenant-ключ: старый перестаёт работать сразу (L63)."""
    _log()
    from factory.services.accounts import AccountStore, slug_of

    if not slug_of(email):
        console.print("[red]Некорректный e-mail.[/red]")
        raise typer.Exit(code=2)
    store = AccountStore(get_settings().accounts_path)
    account = store.rotate_key(slug_of(email))
    if account is None:
        console.print("[red]Аккаунт не найден.[/red]")
        raise typer.Exit(code=1)
    console.print(
        f"[bold]{account.email}[/bold] ({account.slug}): новый tenant-ключ\n"
        f"  [cyan]{account.api_key}[/cyan]"
    )


def _loop_k(settings: Any) -> Any:
    """Множитель петли роста (L65) по фактам на диске.

    Звенья те же, что в плане: релизов на владельца × показов на релиз ×
    конверсия показа в новый забег. Аккаунты — владельцы фабрики, витрины в
    свете — релизы, переходы по `/r/<id>` — показы, приглашения — новые забеги.
    """
    from factory.services.accounts import AccountStore
    from factory.services.clicks import total as clicks_total
    from factory.services.gallery import cards as gallery_cards
    from factory.services.referrals import ReferralStore, loop_k

    return loop_k(
        owners=len(AccountStore(settings.accounts_path).list()) or 1,
        releases=len(gallery_cards(settings.workdir_root)),
        views=clicks_total(settings.clicks_path),
        invites=ReferralStore(
            settings.referrals_path, reward=settings.referral_reward,
        ).total()["invited"],
    )


@referral_app.command("link")
def referral_link(
    email: str = typer.Argument(..., help="E-mail владельца"),
    json_out: bool = typer.Option(False, "--json", help="Печатать как JSON"),
) -> None:
    """Реферальная ссылка владельца: `/login?ref=<код>` (L65)."""
    _log()
    from factory.services.accounts import slug_of
    from factory.services.referrals import ReferralStore, invite_path, invite_url

    slug = slug_of(email)
    if not slug:
        console.print("[red]Некорректный e-mail.[/red]")
        raise typer.Exit(code=2)
    s = get_settings()
    store = ReferralStore(s.referrals_path, reward=s.referral_reward)
    code = store.code_for(slug)
    payload = {
        "slug": slug,
        "code": code,
        "path": invite_path(code),
        "url": invite_url(code, str(getattr(s, "factory_url", "") or "")),
        "reward": store.reward,
    }
    if json_out:
        console.print_json(json.dumps(payload, ensure_ascii=False))
        return
    console.print(f"[bold]{email}[/bold] ({slug})")
    console.print(f"  ссылка:  [cyan]{payload['url']}[/cyan]")
    console.print(
        f"  награда: {store.reward} бесплатных забег(ов) за приглашённого, "
        "который дошёл до релиза"
    )


@referral_app.command("stats")
def referral_stats(
    json_out: bool = typer.Option(False, "--json", help="Печатать как JSON"),
) -> None:
    """Рефералы по владельцам и множитель петли K (L65)."""
    _log()
    from factory.services.referrals import ReferralStore

    s = get_settings()
    store = ReferralStore(s.referrals_path, reward=s.referral_reward)
    owners = [store.stats(slug).as_dict() for slug in store.owners()]
    total = store.total()
    k = _loop_k(s)
    if json_out:
        console.print_json(json.dumps(
            {"owners": owners, "total": total, "k": k.as_dict()},
            ensure_ascii=False,
        ))
        return
    if not owners:
        console.print(
            "[yellow]Приглашений пока нет.[/yellow] Ссылка владельца: "
            "`factory referral link EMAIL` → `/login?ref=<код>`."
        )
    else:
        table = Table(title="Рефералы")
        table.add_column("Владелец")
        table.add_column("Ссылка")
        table.add_column("Приглашено", justify="right")
        table.add_column("До релиза", justify="right")
        table.add_column("Забегов", justify="right")
        for row in owners:
            table.add_row(
                row["slug"],
                row["path"] or "—",
                str(row["invited"]),
                str(row["released"]),
                str(row["credits"]),
            )
        console.print(table)
    console.print(
        f"[bold]Итого:[/bold] владельцев {total['owners']}, приглашений "
        f"{total['invited']}, дошли до релиза {total['released']}, "
        f"начислено забегов {total['credits']}"
    )
    console.print(k.as_line())


@app.command()
def demo() -> None:
    """Полный прогон с auto-approve гейтов (ТОЛЬКО для демо/тестов)."""
    settings = get_settings()
    if not settings.auto_approve_gates:
        console.print(
            "[red]Демо требует FACTORY_AUTO_APPROVE_GATES=true (иначе граф остановится на гейте)."
            "\nУстановите переменную окружения и повторите.[/red]"
        )
        raise typer.Exit(1)
    g = _graph()
    try:
        console.print("[bold]Демо-прогон (auto-approve)[/bold]")
        out = g.run("demo", initial={"project_id": "demo", "thread_id": "demo"})
        _print_state(out)
    finally:
        g.close()


# ------------------------------------------------------------------ web

@app.command()
def web(
    host: str = typer.Option("127.0.0.1", "--host", help="Адрес прослушивания"),
    port: int = typer.Option(8000, "--port", "-p", help="Порт"),
    reload: bool = typer.Option(
        False, "--reload", help="Автоперезагрузка при изменении кода (dev)"
    ),
) -> None:
    """Запустить веб-дашборд (FastAPI + SPA)."""
    _log()
    import uvicorn

    console.print(
        f"[bold]Веб-дашборд: [cyan]http://{host}:{port}[/cyan][/bold]\n"
        "[dim]Гейты решаются прямо в браузере. Остановка: Ctrl+C.[/dim]"
    )
    uvicorn.run(
        "factory.web.app:app",
        host=host,
        port=port,
        reload=reload,
    )


# ------------------------------------------------------------------ worker (L75)

@app.command()
def worker(
    workers: int = typer.Option(
        1, "--workers", "-w", help="Сколько забегов одновременно (сколько воркеров)"
    ),
    name: str = typer.Option("", "--name", help="Имя воркера (видно в /api/queue)"),
    poll: float = typer.Option(2.0, "--poll", help="Пауза между опросами очереди, сек"),
    once: bool = typer.Option(False, "--once", help="Взять не больше одного забега и выйти"),
    drain: bool = typer.Option(False, "--drain", help="Работать, пока очередь не опустеет"),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Воркер очереди забегов (L75): сколько воркеров — столько забегов.

    Забеги ставит в очередь веб (`POST /api/threads/run-async`), но только когда
    задан `FACTORY_DATABASE_URL`. Без базы очередь выключена, и команда честно
    отказывает: забеги идут потоками веб-процесса, как до L75.
    """
    _log()
    from factory.services import run_queue
    from factory.services import worker as worker_service

    if not run_queue.enabled():
        console.print(
            "[yellow]Очередь выключена: FACTORY_DATABASE_URL не задан.[/yellow]\n"
            "[dim]Без базы забеги идут потоками веб-процесса (как до L75).[/dim]"
        )
        raise typer.Exit(code=1)
    snapshot = run_queue.status()
    if not snapshot.get("connected"):
        console.print(
            f"[red]Очередь недоступна:[/red] {snapshot.get('detail') or 'Postgres не отвечает'}"
        )
        raise typer.Exit(code=1)
    if workers < 1:
        console.print("[red]Нужен хотя бы один воркер: --workers 1[/red]")
        raise typer.Exit(code=2)

    if not as_json:
        console.print(
            f"[bold]Воркеров: {workers}[/bold] • в очереди: {snapshot.get('queued', 0)}"
            f" • ждут гейта: {snapshot.get('waiting_gate', 0)}"
            f" • работают: {snapshot.get('running', 0)}"
        )
        console.print("[dim]Остановка: Ctrl+C.[/dim]")

    stop = threading.Event()
    try:
        results = worker_service.serve(
            workers=workers, name=name, poll=poll, once=once, drain=drain, stop=stop,
        )
    except KeyboardInterrupt:  # pragma: no cover — живой Ctrl+C
        stop.set()
        results = []

    if as_json:
        console.print_json(data={"workers": workers, "runs": results})
        return
    if not results:
        console.print("[dim]Забегов не было: очередь пуста.[/dim]")
        return
    table = Table(title="Забеги очереди")
    table.add_column("Забег")
    table.add_column("Поток")
    table.add_column("Статус")
    table.add_column("Гейт / ошибка")
    for item in results:
        table.add_row(
            str(item.get("run_id") or ""),
            str(item.get("thread_id") or ""),
            str(item.get("status") or ""),
            str(item.get("gate_id") or item.get("error") or ""),
        )
    console.print(table)


# ------------------------------------------------- пул инфраструктуры (L77)


@infra_pool_app.command("status")
def infra_pool_status_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Сколько слотов в пуле и сколько готово к выдаче прямо сейчас (L77/L89)."""
    from factory.services import infra_pool

    settings = get_settings()
    view = infra_pool.status(settings)
    if as_json:
        console.print_json(json.dumps(view, ensure_ascii=False))
        return
    auto = "автопул вкл" if view["auto"] else "автопул выкл"
    console.print(
        f"[bold]Пул инфраструктуры[/bold]: всего {view['total']}, "
        f"свободно {view['free']}, занято {view['leased']}, "
        f"цель {view['target']} ({auto}) — {view['path']}"
    )
    if view["free"]:
        return
    if view["refillable"]:
        # L89: zero-config — пул наполнится сам, команда нужна только для скорости.
        console.print(
            "[yellow]Свободных слотов нет[/yellow], но пул наполнится сам при следующем "
            "запуске (`factory infra pool auto` — сделать это сейчас)."
        )
        return
    console.print(
        "[yellow]Свободных слотов нет[/yellow] — продукт-приложение останется на SQLite. "
        "Наполнить: `factory infra pool seed --count 4` (нужны "
        "FACTORY_SUPABASE_ACCESS_TOKEN и FACTORY_SUPABASE_ORG_ID) или "
        "`factory infra pool add --db-url ...` своим доступом."
    )


@infra_pool_app.command("auto")
def infra_pool_auto_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Обслужить пул самим: вернуть брошенные слоты и дозаправить (L89)."""
    from factory.services import infra_pool

    settings = get_settings()
    result = infra_pool.auto_step(settings)
    if as_json:
        console.print_json(json.dumps(result, ensure_ascii=False))
        return
    for slot_id in result["freed"]:
        console.print(f"[green]↩[/green] слот {slot_id} вернулся в пул")
    for slot in result["added"]:
        console.print(
            f"[green]+[/green] слот {slot['slot_id']} ({slot['kind']}): "
            f"{', '.join(slot['env']) or 'без переменных'}"
        )
    color = "green" if result["ok"] else "yellow"
    console.print(f"[{color}]{result['detail']}[/{color}]")


@infra_pool_app.command("seed")
def infra_pool_seed_cmd(
    count: int = typer.Option(4, "--count", "-n", help="Сколько слотов создать"),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Наполнить пул проектами Supabase токенами фабрики (L72 -> L77)."""
    from factory.services import infra_pool

    settings = get_settings()
    result = infra_pool.seed(settings, count)
    if as_json:
        console.print_json(json.dumps(result, ensure_ascii=False))
        return
    for slot in result["added"]:
        console.print(
            f"[green]+[/green] слот {slot['slot_id']} ({slot['kind']}): "
            f"{', '.join(slot['env']) or 'без переменных'}"
        )
    color = "green" if result["ok"] else "yellow"
    console.print(f"[{color}]{result['detail']}[/{color}]")


@infra_pool_app.command("add")
def infra_pool_add_cmd(  # noqa: PLR0913 — параметры слота: база, ключи и заметка
    db_url: str = typer.Option("", "--db-url", help="Строка подключения (DATABASE_URL)"),
    api_url: str = typer.Option("", "--api-url", help="Адрес API (SUPABASE_URL)"),
    anon_key: str = typer.Option("", "--anon-key", help="Публичный ключ (SUPABASE_ANON_KEY)"),
    service_key: str = typer.Option("", "--service-key", help="Серверный ключ (серверные роли)"),
    ref: str = typer.Option("", "--ref", help="ID проекта у провайдера"),
    note: str = typer.Option("", "--note", help="Заметка владельца"),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Добавить в пул готовый доступ, заведённый руками (свой Supabase и т.п.)."""
    from factory.services import infra_pool

    settings = get_settings()
    slot = infra_pool.add(
        settings,
        db_url=db_url,
        api_url=api_url,
        anon_key=anon_key,
        service_key=service_key,
        project_ref=ref,
        note=note,
    )
    if slot is None:
        console.print(
            "[red]Слот не добавлен[/red] — нужен хотя бы один доступ или пул переполнен."
        )
        raise typer.Exit(code=1)
    if as_json:
        console.print_json(json.dumps(slot.public(), ensure_ascii=False))
        return
    console.print(
        f"[green]В пуле слот {slot.slot_id}[/green]: "
        f"{', '.join(sorted(slot.env_vars())) or 'без переменных'}"
    )


@infra_pool_app.command("release")
def infra_pool_release_cmd(
    project: str = typer.Option(..., "--project", "-p", help="Продукт, за которым слот"),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Вернуть в пул слот, занятый продуктом (продукт удалён или переехал)."""
    from factory.services import infra_pool

    settings = get_settings()
    slot = infra_pool.release(settings, project)
    if slot is None:
        if as_json:
            console.print_json(json.dumps({"released": None}, ensure_ascii=False))
        else:
            console.print(f"[yellow]За продуктом {project} слота нет.[/yellow]")
        return
    if as_json:
        console.print_json(json.dumps(slot.public(), ensure_ascii=False))
        return
    console.print(f"[green]Слот {slot.slot_id} снова свободен[/green] (был за {project}).")


# ------------------------------------------------------------------ deploy
# ------------------------------------------------------------------ signals

@app.command()
def signals(limit: int = typer.Option(8, "--limit", "-l", help="Сколько сигналов собрать")) -> None:
    """Собрать реальные сигналы трендов (HackerNews/GitHub/PH) — диагностика."""
    _log()
    from factory.services.signal_sources import build_signal_sources, collect_signals

    sources = build_signal_sources(mock=False)
    collected = collect_signals(sources, limit_per_source=limit)
    console.print(f"[bold]Собрано сигналов: {len(collected)}[/bold]")
    for s in collected[:15]:
        console.print(f"  [cyan]{s}[/cyan]")
    if not collected:
        console.print("[yellow]Нет сигналов (возможно, нет сети или rate-limit).[/yellow]")


@app.command()
def deploy(project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)")) -> None:
    """Деплой проекта на free-tier хостинг (dry-run без токена)."""
    _log()
    from factory.config import get_settings
    from factory.services.deployer import Deployer

    s = get_settings()
    # L72: те же настройки, что у графа и веба (включая `FACTORY_SUPABASE_*`).
    d = Deployer.from_settings(s)
    res = d.deploy(project_id)
    console.print(
        f"[bold]{'OK' if res.ok else 'FAIL'}[/bold] platform={res.platform} dry={res.dry_run}"
    )
    console.print(f"URL: [cyan]{res.url}[/cyan]")
    if res.badge:
        badge = res.badge
        state = "вставлен" if badge.get("applied") else "не вставлен"
        link = "со ссылкой" if badge.get("linked") else "без ссылки"
        console.print(
            f"Бейдж: {state} ({badge.get('page') or '—'}), {link}, "
            f"причина: {badge.get('reason') or '—'}"
        )
    if res.backend:
        console.print(
            f"Backend: {res.backend.get('framework')} "
            f"{res.backend.get('entry')} (`{res.backend.get('start_command')}`)"
        )
    if res.reason:
        console.print(f"Reason: {res.reason}")
    if res.log:
        console.print(f"Log: {res.log[-300:]}")
    if res.manifest_path:
        console.print(f"Manifest: {res.manifest_path}")


@app.command()
def showcase(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    out: str = typer.Option(
        "", "--out", "-o", help="Куда положить HTML (по умолчанию showcase.html проекта)",
    ),
    json_out: bool = typer.Option(False, "--json", help="Печатать карточку релиза как JSON"),
) -> None:
    """Витрина релиза: HTML-страница продукта для людей (L59)."""
    _log()
    from factory.services import showcase as showcase_service

    if not showcase_service.valid_project_id(project_id):
        console.print("[red]Недопустимый ID проекта.[/red]")
        raise typer.Exit(code=2)
    s = get_settings()
    pdir = Path(s.workdir_root) / project_id[:32]
    card = showcase_service.read_card(pdir)
    if card is None:
        console.print(
            f"[yellow]Витрины нет: в {pdir} нет ни showcase.json, ни release.json.[/yellow]\n"
            "Сначала доведите поток до шага release (`factory run` / `factory resume`)."
        )
        raise typer.Exit(code=1)
    if json_out:
        console.print_json(json.dumps(card.as_dict(), ensure_ascii=False))
        return
    if out:
        target = Path(out).expanduser()
    else:
        target = pdir / "showcase.html"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # `base_url` — публичный адрес фабрики: из него витрина берёт `canonical`
        # на собственный `/p/<id>` (L78). Не задан — ссылки не будет.
        target.write_text(
            showcase_service.render(card, base_url=s.factory_url), encoding="utf-8",
        )
    except OSError as exc:
        console.print(f"[red]Не записалось: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    public = showcase_service.is_public(card)
    console.print(
        f"[bold]Витрина:[/bold] {target}\n"
        f"  продукт: {'в свете ✅' if public else 'НЕ в свете ⏳'}"
    )
    if card.live_url:
        console.print(f"  живой адрес: [cyan]{card.live_url}[/cyan]")
    console.print(
        f"  веб-страница: [cyan]/p/{card.project_id}[/cyan] (когда `factory web` запущен)"
    )
    console.print(
        "[dim]  read-only: без скриптов, без ключей, наружу — только то, что в свете[/dim]"
    )


@app.command()
def kit(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    out: str = typer.Option(
        "", "--out", "-o", help="Куда положить текст кита (по умолчанию рядом с проектом)",
    ),
    json_out: bool = typer.Option(False, "--json", help="Печатать кит как JSON"),
    channel: str = typer.Option(
        "", "--channel", "-c", help="Метка площадки в короткой ссылке: x, tiktok, …",
    ),
) -> None:
    """Контент-кит релиза: тред для X, описание для TikTok, короткая ссылка (L62)."""
    _log()
    from factory.services import clicks as clicks_service
    from factory.services import content_kit as kit_service
    from factory.services import showcase as showcase_service

    if not showcase_service.valid_project_id(project_id):
        console.print("[red]Недопустимый ID проекта.[/red]")
        raise typer.Exit(code=2)
    s = get_settings()
    pdir = Path(s.workdir_root) / project_id[:32]
    build = kit_service.build(
        pdir, project_id, factory_url=s.factory_url, channel=channel,
    )
    if build is None:
        console.print(
            f"[yellow]Кита нет: в {pdir} нет ни showcase.json, ни release.json.[/yellow]\n"
            "Сначала доведите поток до шага release (`factory run` / `factory resume`)."
        )
        raise typer.Exit(code=1)
    try:
        kit_service.write_kit(pdir, build)
    except OSError as exc:
        console.print(f"[red]Кит не записался: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    stats = clicks_service.read(project_id, s.clicks_path)
    if json_out:
        payload = build.as_dict()
        payload["clicks"] = stats.as_dict()
        console.print_json(json.dumps(payload, ensure_ascii=False))
        return
    text = build.as_text(clicks=stats)
    if out:
        target = Path(out).expanduser()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            console.print(f"[red]Не записалось: {exc}[/red]")
            raise typer.Exit(code=1) from exc
        console.print(f"[bold]Кит:[/bold] {target}")
    else:
        console.print(text)
    console.print(f"[dim]{kit_service.kit_line(build, stats)}[/dim]")
    if build.short_link:
        console.print(
            f"[dim]  короткая ссылка работает при `factory web`: {build.short_link}[/dim]"
        )


@app.command()
def gallery(
    json_out: bool = typer.Option(False, "--json", help="Печатать галерею как JSON"),
    limit: int = typer.Option(20, "--limit", "-n", help="Сколько карточек показать"),
    stats: bool = typer.Option(
        False, "--stats", help="Показать честный счётчик: показы витрин и переходы (L78)",
    ),
) -> None:
    """Публичная галерея релизов: что уже в свете и что видно людям (L64, L78)."""
    _log()
    from factory.services import clicks as clicks_service
    from factory.services import gallery as gallery_service

    s = get_settings()
    root = Path(s.workdir_root)
    cards_items = gallery_service.items(root, limit=max(1, limit))
    templates = gallery_service.niche_catalog(root)
    counters = (
        {item.project_id: clicks_service.read(item.project_id, s.clicks_path)
         for item in cards_items}
        if stats
        else {}
    )
    if json_out:
        payload: dict[str, Any] = {
            "count": len(cards_items),
            "items": [item.as_dict() for item in cards_items],
            "templates": [t.slug for t in templates],
            "base_url": s.factory_url,
        }
        if stats:
            payload["stats"] = {pid: row.as_dict() for pid, row in counters.items()}
            payload["summary"] = clicks_service.summary(s.clicks_path)
        console.print_json(json.dumps(payload, ensure_ascii=False))
        return
    if not cards_items:
        console.print(
            "[yellow]В галерее пусто: ни один релиз ещё не вышел в свет.[/yellow]\n"
            "Галерея и /templates наполняются из showcase.json и template.json."
        )
        return
    for item in cards_items:
        line = item.as_line()
        if stats:
            line = f"{line} | {counters[item.project_id].as_line()}"
        console.print(line)
    console.print(
        f"[dim]всего в галерее: {len(cards_items)}, шаблонов ниш: {len(templates)}; "
        "страницы: /gallery, /templates, /sitemap.xml (при `factory web`)[/dim]"
    )
    if stats:
        summary = clicks_service.summary(s.clicks_path)
        console.print(
            f"[dim]честный счётчик: показов витрин {summary['views']}, "
            f"переходов по /r/ {summary['clicks']} "
            "(краулеры в показы не считаются)[/dim]"
        )


@app.command()
def templates(
    json_out: bool = typer.Option(False, "--json", help="Печатать шаблоны как JSON"),
    limit: int = typer.Option(20, "--limit", "-n", help="Сколько шаблонов показать"),
) -> None:
    """Шаблоны ниш из NicheThesis: готовые нишевые стратегии релизов (L64)."""
    _log()
    from factory.services import gallery as gallery_service

    root = Path(get_settings().workdir_root)
    rows = gallery_service.niche_catalog(root)[: max(1, limit)]
    if json_out:
        console.print_json(
            json.dumps(
                {"count": len(rows), "templates": [t.as_dict() for t in rows]},
                ensure_ascii=False,
            )
        )
        return
    if not rows:
        console.print(
            "[yellow]Шаблонов нет: ни у одного релиза в свете нет нишевой "
            "стратегии выше порога.[/yellow]"
        )
        return
    for template in rows:
        console.print(template.as_line())


@app.command()
def demos(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    json_out: bool = typer.Option(False, "--json", help="Печатать демо как JSON"),
    limit: int = typer.Option(20, "--limit", "-n", help="Сколько демо показать"),
) -> None:
    """Демо под нишу лида: страница предприятия со ссылкой на продукт (L66)."""
    _log()
    from factory.services import lead_demo as lead_demo_service
    from factory.services import showcase as showcase_service

    if not showcase_service.valid_project_id(project_id):
        console.print("[red]Недопустимый ID проекта.[/red]")
        raise typer.Exit(code=2)
    s = get_settings()
    root = Path(s.workdir_root)
    rows = lead_demo_service.list_demos(root, project_id)[: max(1, limit)]
    if json_out:
        console.print_json(
            json.dumps(
                {
                    "count": len(rows),
                    "project_id": project_id,
                    "demos": [demo.as_dict() for demo in rows],
                    "base_url": s.factory_url,
                },
                ensure_ascii=False,
            )
        )
        return
    if not rows:
        console.print(
            f"[yellow]Демо нет: у проекта {project_id} в {root} нет ни одной "
            "страницы под нишу лида.[/yellow]\n"
            "Демо собираются на шаге release — только когда продукт уже в свете."
        )
        return
    for demo in rows:
        console.print(demo.as_line())
    console.print(
        f"[dim]демо: {len(rows)}; страницы /d/<проект>/<лид> работают при `factory web`[/dim]"
    )


@app.command()
def report(
    thread_id: str = typer.Option("default", "--thread", "-t", help="ID потока"),
    notify: bool = typer.Option(False, "--notify", help="Отправить отчёт в Telegram владельцу"),
) -> None:
    """Ежедневный отчёт по метрикам без прогона графа (для cron).

    Метрики берутся из MetricsAggregator (metrics.json / Plausible / deploy_only),
    рекомендация — от ReportAgent. Гейт KILL_CONTINUE НЕ создаётся: это
    read-only снимок, решение принимает владелец отдельно.
    """
    _log()
    from factory.agents.growth import ReportAgent
    from factory.config import get_settings
    from factory.services.metrics import MetricsAggregator
    from factory.services.notifier import Notifier
    from factory.services.observation import mark_launch, window_for

    s = get_settings()
    g = _graph()
    try:
        st = g.get_state(thread_id)
        if not st:
            console.print(f"[red]Поток {thread_id} не найден[/red]")
            raise typer.Exit(code=1)
        pid = st.get("project_id") or thread_id

        agg = MetricsAggregator(
            workdir_root=s.workdir_root,
            plausible_api_key=s.plausible_api_key,
            plausible_site_id=s.plausible_site_id,
            timeout_seconds=s.metrics_timeout_seconds,
            stripe_api_key=s.stripe_api_key,
        )
        deploy = st.get("deploy_result")
        snapshot = agg.collect(pid, deploy)
        metrics = {
            "dau": snapshot.dau,
            "conversion": snapshot.conversion,
            "mrr": snapshot.mrr,
            "retention": snapshot.retention,
        }
        # Окно наблюдения (L23): тот же детерминированный расчёт, что в reporting_node,
        # иначе cron-отчёт советовал бы «kill» проекту, который живёт первый день.
        project_dir = Path(s.workdir_root) / pid
        deploy_created = deploy.get("created_at") if isinstance(deploy, dict) else None
        if isinstance(deploy, dict) and deploy.get("ok") and not deploy.get("dry_run"):
            mark_launch(project_dir, launched_at=deploy_created)
        window = window_for(project_dir, fallback=deploy_created)
        reporter = ReportAgent(g.llm)
        rec = reporter.recommend(metrics, window=window)
        text = reporter.daily_report(pid, metrics, rec, window=window)
        if not snapshot.has_data:
            text += (
                "\n\n> Метрики не собраны (нет metrics.json, Plausible и успешного деплоя). "
                "Рекомендация основана на отсутствии данных."
            )
        # Экономика (L27): тот же расчёт, что в reporting_node, — расход на LLM
        # в деньгах и окупаемость против MRR потока.
        from factory.services.economics import spend_line

        spend = g.llm.spend_for_project(pid)
        if spend is not None:
            text += f"\n\n{spend_line(spend, mrr_usd=snapshot.mrr)}"
        # Множитель петли (L65): та же формула, что в `factory referral stats`.
        # Без данных звено даёт ноль — и в отчёте видно, что петля ещё не замкнута.
        try:
            text += f"\n\n**Петля роста:** {_loop_k(s).as_line()}"
        except Exception:  # noqa: BLE001 — счётчик не должен ломать отчёт
            pass

        console.print(text)
        console.print(f"[dim]source={snapshot.source}[/dim]")

        if notify:
            Notifier(
                bot_token=s.telegram.get("bot_token", ""),
                chat_id=s.telegram.get("chat_id", ""),
            ).notify(text)
    finally:
        g.close()


# ------------------------------------------------------------------ cost


@app.command()
def cost(
    project_id: str = typer.Option("", "--project", "-p", help="Поток (по умолчанию все)"),
    json_output: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Сколько денег стоил LLM: сегодня и по потокам (юнит-экономика, L27).

    Читает llm_usage.json (дневной счётчик провайдеров) и llm_spend.json
    (накопительно по потокам). Ничего не запускает и денег не тратит.
    """
    import json as _json

    from factory.config import get_settings
    from factory.services.economics import SpendLedger, read_daily_usage, requests_word

    s = get_settings()
    root = Path(s.workdir_root).parent
    ledger = SpendLedger(root)
    if project_id:
        spend = ledger.for_project(project_id)
        if spend is None:
            console.print(f"[yellow]По потоку {project_id} расходов LLM не записано[/yellow]")
            raise typer.Exit(code=1)
        if json_output:
            console.print_json(_json.dumps(spend.as_dict(), ensure_ascii=False))
            return
        console.print(f"[bold]Поток {project_id}:[/bold]")
        console.print(f"  запросов: {spend.requests}")
        console.print(
            f"  токенов: {spend.tokens} (вход {spend.prompt_tokens}, "
            f"выход {spend.completion_tokens})"
        )
        console.print(f"  расход: ${spend.est_cost_usd:.4f}")
        if not spend.cost_known:
            console.print(
                f"  [yellow]{spend.unpriced_requests} вызовов без известной цены — "
                "сумма является оценкой снизу[/yellow]"
            )
        console.print(f"  период: {spend.first_date} … {spend.last_date}")
        for name, prov in sorted(spend.by_provider.items()):
            n = int(prov.get("requests") or 0)
            console.print(
                f"  {name}: {n} {requests_word(n)}, "
                f"{prov.get('tokens', 0)} токенов, "
                f"${float(prov.get('est_cost_usd') or 0.0):.4f}"
            )
        return

    daily = read_daily_usage(root)
    projects = ledger.all()
    if json_output:
        console.print_json(
            _json.dumps(
                {"daily": daily, "projects": [p.as_dict() for p in projects]},
                ensure_ascii=False,
            )
        )
        return

    console.print(f"[bold]Расход LLM за {daily.get('date') or '—'}:[/bold]")
    providers = daily.get("providers") or {}
    if not providers:
        console.print("  (нет записей: вызовов LLM сегодня не было)")
    for name, raw in sorted(providers.items()):
        source = raw.get("price_source") or "—"
        n = int(raw.get("requests_used") or 0)
        console.print(
            f"  {name}: {n} {requests_word(n)}, "
            f"{raw.get('tokens_used', 0)} токенов "
            f"(вход {raw.get('prompt_tokens', 0)}, выход {raw.get('completion_tokens', 0)}), "
            f"${float(raw.get('est_cost_usd') or 0.0):.4f} — цена: {source}"
        )
    console.print("\n[bold]По потокам (накопительно):[/bold]")
    if not projects:
        console.print("  (пока пусто)")
    for spend in projects:
        flag = "" if spend.cost_known else " (оценка снизу)"
        console.print(
            f"  {spend.project_id}: ${spend.est_cost_usd:.4f} "
            f"за {spend.requests} {requests_word(spend.requests)} "
            f"({spend.tokens} токенов){flag}"
        )
    console.print(f"\n[dim]Всего по потокам: ${sum(p.est_cost_usd for p in projects):.4f}[/dim]")


@app.command("product-metrics")
def product_metrics_cmd(
    json_output: bool = typer.Option(False, "--json", help="Машинный вывод"),
    public: bool = typer.Option(
        False, "--public", help="То, что уходит наружу (L79): без путей и денег владельца",
    ),
    out: str = typer.Option(
        "", "--out", help="Записать публичную HTML-страницу метрик в файл",
    ),
) -> None:
    """Продуктовые метрики (L73): TTFV, retention 7/30, win rate, себестоимость, оплата.

    Читает только файлы: журнал событий `data/product_events.jsonl`, аккаунты,
    журнал оплат и `llm_spend.json`. Ничего не запускает и денег не тратит.
    Где данных нет, там честное «когорты нет» / «замеров нет», а не ноль.

    `--out` пишет ту же публичную страницу «Числа фабрики», что открывается на
    `/metrics` (L79), `--public` печатает её снимок машинно — без выручки, числа
    аккаунтов и пути к журналу на диске.
    """
    from factory.services import metrics_public, product_metrics

    settings = get_settings()
    snap = product_metrics.snapshot(settings)
    if out:
        target = Path(out).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            metrics_public.render(
                metrics_public.public_snapshot(snap), base_url=settings.factory_url,
            ),
            encoding="utf-8",
        )
        console.print(f"Публичная страница метрик: {target}")
        return
    if public:
        console.print_json(
            json.dumps(metrics_public.public_snapshot(snap), ensure_ascii=False),
        )
        return
    if json_output:
        console.print_json(json.dumps(snap, ensure_ascii=False))
        return
    for line in product_metrics.as_lines(snap):
        console.print(line)


# ------------------------------------------------------------------ listen

@app.command()
def listen(thread_id: str = typer.Option("default", "--thread", "-t")) -> None:
    """Интерактивный режим: граф останавливается на гейтах, владелец решает в консоли."""
    g = _graph()
    try:
        state = g.run(thread_id, initial={"project_id": thread_id, "thread_id": thread_id})
        _print_state(state)
        for _ in range(20):
            pending = g.gates.pending_for(thread_id)
            if not pending:
                console.print(
                    "[green]Нет открытых гейтов. Поток завершён или ждёт новых событий.[/green]"
                )
                break
            for gate in pending:
                console.print(
                    f"\n[yellow]⏳ Гейт: {gate.gate_id} ({gate.gate_type.value})\n"
                    f"{gate.description}[/yellow]"
                )
                choice = typer.prompt("approve / reject / skip", default="approve")
                if choice == "skip":
                    continue
                g.gates.decide(
                    gate.gate_id, approved=(choice == "approve"), decided_by="console-owner"
                )
                console.print("[green]Гейт решён. Продолжаю граф...[/green]")
                state = g.run(thread_id)
                _print_state(state)
    finally:
        g.close()


# ------------------------------------------------------------------ dce-check

@app.command("dce-check")
def dce_check(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root с design.json)"),
    rebaseline: bool = typer.Option(
        False, "--rebaseline", help="Переснять эталон visual-diff (после изменения макета)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Печатать отчёт в JSON"),
) -> None:
    """Приёмка макета проекта гейтами DCE (Design Contract Enforcer).

    Ручной прогон без графа: берёт `design.json` из каталога проекта, собирает
    контракт и спеки, снимает эталон (если его ещё нет) и печатает вердикт по
    гейтам. Код возврата: 0 — `pass`, 1 — `fail`/`error`, 2 — прогон не состоялся
    (нет макета или `dce`).
    """
    _log()
    from factory.domain.design import DesignSpec
    from factory.services.design_contract import DceRunner

    s = get_settings()
    workdir = Path(s.workdir_root) / project_id
    design_path = workdir / "design.json"
    if not design_path.is_file():
        console.print(f"[red]Нет макета: {design_path}[/red]")
        raise typer.Exit(code=2)

    runner = DceRunner(
        binary=s.dce_bin,
        widths=s.dce_widths,
        timeout_seconds=s.dce_timeout_seconds,
        rebaseline=rebaseline or s.dce_rebaseline,
        enabled=True,
    )
    if not runner.available():
        console.print(
            f"[red]dce не найден: {runner.binary!r} "
            "(установите dce в PATH или задайте FACTORY_DCE_BIN)[/red]"
        )
        raise typer.Exit(code=2)

    design = DesignSpec.model_validate_json(design_path.read_text(encoding="utf-8"))
    report = runner.run(workdir, design, project_id=project_id)
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        _print_dce_report(report)
    if report.verdict != "pass":
        raise typer.Exit(code=1)


# ------------------------------------------------------------------ browser-check


def _print_browser_report(report: BrowserReport) -> None:
    """Браузерный прогон: вердикт, диффы по экранам, находки с адресом."""
    from factory.services.browser_verify import issues_as_lines

    styles = {"pass": "green", "fail": "red", "error": "yellow"}
    verdict = styles.get(report.verdict, "yellow")
    console.print(f"[bold {verdict}]{report.verdict}[/bold {verdict}] — {report.summary_line()}")
    if report.page:
        console.print(f"страница: {report.page}", soft_wrap=True)
    for diff in report.diffs:
        state = "эталон снят" if diff.baseline_created else f"{diff.ratio:.1f}% ({diff.band})"
        console.print(
            f"[dim]• {diff.viewport} {diff.width}×{diff.height}: {state}[/dim]", soft_wrap=True
        )
    for line in issues_as_lines(report, limit=12):
        console.print(f"[red]•[/red] {line}", soft_wrap=True)


@app.command("browser-check")
def browser_check(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    rebaseline: bool = typer.Option(
        False, "--rebaseline",
        help="Переснять эталон скриншотов (после намеренной правки вёрстки)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Печатать отчёт в JSON"),
) -> None:
    """Браузерный визуальный цикл проекта: скриншот → дифф → находка (L94).

    Ручной прогон без графа: открывает стартовую страницу продукта на двух
    экранах (1280×800 и 390×844), снимает скриншоты, сравнивает с замороженным
    эталоном и печатает вердикт с адресами расхождений. Код возврата: 0 —
    `pass`, 1 — `fail`, 2 — прогон не состоялся (нет страницы, браузера или
    прогон выключен).
    """
    _log()
    from factory.services.browser_verify import BrowserVerifier

    s = get_settings()
    workdir = Path(s.workdir_root) / project_id
    if not workdir.is_dir():
        console.print(f"[red]Нет каталога проекта: {workdir}[/red]")
        raise typer.Exit(code=2)
    verifier = BrowserVerifier(
        enabled=True,
        timeout_seconds=s.browser_timeout_seconds,
        diff_threshold_pct=s.browser_diff_threshold_pct,
        rebaseline=rebaseline or s.browser_rebaseline,
    )
    report = verifier.run(workdir, project_id=project_id)
    if as_json:
        typer.echo(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        _print_browser_report(report)
    if report.verdict == "fail":
        raise typer.Exit(code=1)
    if report.verdict != "pass":
        raise typer.Exit(code=2)


# ------------------------------------------------------------------ sketch


def _print_sketch(sketch: Any) -> None:
    """Набросок для человека: суть, выгоды, шаги и призыв (L96)."""
    console.print(f"[bold]{sketch.title}[/bold]")
    if sketch.one_liner and sketch.one_liner != sketch.title:
        console.print(f"[dim]{sketch.one_liner}[/dim]", soft_wrap=True)
    if sketch.essence:
        console.print(sketch.essence, soft_wrap=True)
    if sketch.benefits:
        console.print("\n[bold]Что вы получите[/bold]")
        for item in sketch.benefits:
            console.print(f"  • [bold]{item.title}[/bold] — {item.detail}", soft_wrap=True)
    if sketch.how:
        console.print("\n[bold]Как это работает[/bold]")
        for number, step in enumerate(sketch.how, start=1):
            console.print(f"  {number}. {step}", soft_wrap=True)
    if sketch.cta:
        console.print(f"\n[green]Кнопка:[/green] {sketch.cta}")
    source = "уточнено моделью" if sketch.source == "llm" else "черновик без модели"
    note = f" · {sketch.note}" if sketch.note else ""
    console.print(f"[dim]{source}, {sketch.elapsed_ms} мс{note}[/dim]", soft_wrap=True)


@app.command("sketch")
def sketch_cmd(
    idea: str = typer.Argument("", help="Идея своими словами (или --idea-file)"),
    idea_file: str = typer.Option("", "--idea-file", help="Файл с идеей"),
    enrich: bool = typer.Option(
        False, "--enrich", help="Уточнить набросок моделью (ждём не дольше таймаута)"
    ),
    project_id: str = typer.Option(
        "", "--project", "-p", help="Положить набросок на черновик превью проекта"
    ),
    as_json: bool = typer.Option(False, "--json", help="Печатать набросок в JSON"),
) -> None:
    """Набросок за секунды: суть проекта и выгоды человеческими словами (L96).

    Детерминированно и без сети: из слов идеи собирается ответ — что это, кому,
    какие три выгоды, как это работает и с чего начать. `--enrich` просит
    модель переписать набросок живее, но ждёт не дольше таймаута: не успела —
    печатается черновик с причиной в `note`. `--project` кладёт набросок на
    живой черновик превью (если черновик есть).
    """
    _log()
    from factory.services import first_paint
    from factory.services import sketch as sk

    text = _user_idea_from(idea, idea_file)
    if not text.strip():
        console.print("[red]Нужна идея: что строим?[/red]")
        raise typer.Exit(code=2)
    s = get_settings()
    llm = None
    if enrich:
        from factory.llm import LLMClient

        llm = LLMClient(s)
    result = sk.sketch_of(text, llm=llm)
    payload = result.as_dict()
    if project_id:
        stored = first_paint.set_sketch(s.workdir_root, project_id, result)
        payload["stored"] = stored is not None
        payload["preview_url"] = f"/preview/{project_id}/"
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    _print_sketch(result)
    if project_id:
        if payload.get("stored"):
            console.print(f"[dim]набросок встал на черновик: /preview/{project_id}/[/dim]")
        else:
            console.print(
                "[yellow]Черновика превью нет — набросок только показан[/yellow]", soft_wrap=True
            )


# ------------------------------------------------------------------ live

@app.command("live")
def live_cmd(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    port: int = typer.Option(0, "--port", "-p", help="Порт dev-сервера (0 — свободный)"),
    serve: bool = typer.Option(False, "--serve", help="Держать сервер запущенным до Ctrl-C"),
    checkpoint: str = typer.Option(
        "", "--checkpoint", help="Закоммитить текущее состояние продукта (сообщение)"
    ),
    restore: str = typer.Option("", "--restore", help="Вернуть файлы продукта к коммиту sha"),
    timeline_only: bool = typer.Option(
        False, "--timeline", help="Показать таймлайн продукта и выйти"
    ),
    as_json: bool = typer.Option(False, "--json", help="Печатать результат в JSON"),
) -> None:
    """Живое окружение продукта: dev-сервер, live reload и git-цикл (L95).

    Без флагов поднимает dev-сервер на loopback и печатает адрес: страница
    отдаётся как есть, но сама подключает клиента живой перезагрузки (CSS
    подменяется на месте, остальное — перезагрузкой). `--serve` держит
    процесс до Ctrl-C, `--checkpoint` и `--restore` двигают git-таймлайн
    продукта: точка сохраняется коммитом, возврат делается новым коммитом —
    история не переписывается.
    """
    _log()
    from factory.services import live_dev as ld

    s = get_settings()
    workdir = Path(s.workdir_root) / project_id
    if not workdir.is_dir():
        console.print(f"[red]Нет каталога проекта: {workdir}[/red]")
        raise typer.Exit(code=2)

    payload: dict[str, Any] = {"project_id": project_id}
    if restore:
        result = ld.restore(workdir, restore)
        if not result.get("restored"):
            console.print(f"[red]Не вернулись: {result.get('reason') or 'неизвестно'}[/red]")
            raise typer.Exit(code=2)
        payload["restore"] = result
        console.print(
            f"[green]Продукт возвращён к {result.get('short') or restore}[/green]"
            f" — {result.get('reason') or ''}".rstrip(" —"),
            soft_wrap=True,
        )
    if checkpoint:
        saved = ld.checkpoint(workdir, message=checkpoint)
        payload["checkpoint"] = saved
        if saved.get("created"):
            console.print(f"[green]Точка на таймлайне: {saved.get('short')}[/green]")
        else:
            console.print("[yellow]Коммитить нечего — рабочая копия чистая[/yellow]")

    if timeline_only:
        items = ld.timeline(workdir)
        payload["timeline"] = [item.as_dict() for item in items]
        if not as_json:
            _print_timeline(items)
        else:
            typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    started = ld.start_server(s.workdir_root, project_id, port=port)
    payload["server"] = started
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        console.print(f"[bold green]dev-сервер:[/bold green] {started.get('url')}", soft_wrap=True)
        console.print(f"дашборд: /live/{project_id}  ·  Ctrl-C — остановить", soft_wrap=True)
    if not serve:
        return
    stop = threading.Event()
    try:
        while not stop.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        console.print("[dim]останавливаю dev-сервер…[/dim]")
    finally:
        ld.stop_server(project_id)


@app.command("ide")
def ide_cmd(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    check: bool = typer.Option(False, "--check", help="Прогнать проверки продукта"),
    deep: bool = typer.Option(
        False, "--deep", help="Вместе с --check: ещё и проектный CI (pytest/ruff/npm)"
    ),
    commit: str = typer.Option("", "--commit", help="Закоммитить изменения с сообщением"),
    ask: str = typer.Option("", "--ask", help="Задача агенту внутри IDE словами (L100)"),
    as_json: bool = typer.Option(False, "--json", help="Печатать всё в JSON"),
) -> None:
    """IDE продукта из консоли: дерево, git, проверки, коммит и агент (L97/L100).

    Та же IDE, что открывается в браузере по `/ide/<project_id>`, но без
    браузера: какие файлы есть в продукте, что изменилось в git, что говорят
    проверки. Коммит — только по явному `--commit`: сама команда ничего не
    коммитит и не пушит. `--ask` отдаёт задачу агенту внутри IDE: он пишет
    файлы через те же замки, что и кнопка Save, а при ухудшении проверок
    возвращает файлы как было.
    """
    _log()
    from factory.services import ide

    s = get_settings()
    tree = ide.tree(s.workdir_root, project_id)
    payload: dict[str, Any] = {
        "project_id": project_id,
        "tree": tree,
        "git": ide.git_state(s.workdir_root, project_id),
        "preview": ide.preview_of(s.workdir_root, project_id),
        "page_url": f"/ide/{project_id}",
    }
    if check:
        payload["checks"] = ide.check(s.workdir_root, project_id, deep=deep)
    if ask:
        from factory.llm import LLMClient
        from factory.services import ide_agent

        payload["agent"] = ide_agent.run(
            s.workdir_root, project_id, ask, LLMClient(s),
        )
        payload["tree"] = ide.tree(s.workdir_root, project_id)
        payload["git"] = ide.git_state(s.workdir_root, project_id)
    if commit:
        payload["commit"] = ide.git_commit(s.workdir_root, project_id, commit)
        payload["git"] = ide.git_state(s.workdir_root, project_id)
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    _print_ide(payload)
    return


def _print_ide(payload: dict[str, Any]) -> None:
    """IDE в консоли: файлы, git-состояние, проверки и результат коммита (L97)."""
    tree = payload.get("tree") or {}
    files = tree.get("files") or []
    if files:
        table = Table(title=f"Файлы продукта: {payload.get('project_id', '')}")
        table.add_column("Путь")
        table.add_column("Язык")
        table.add_column("Байт", justify="right")
        for item in files[:40]:
            table.add_row(str(item.get("path", "")), str(item.get("lang", "")),
                          str(item.get("size", 0)))
        console.print(table)
        if tree.get("truncated"):
            console.print("[yellow]Список обрезан — файлов больше[/yellow]")
    else:
        console.print("[yellow]В продукте нет текстовых файлов[/yellow]")
    git = payload.get("git") or {}
    if git.get("is_repo"):
        console.print(
            f"[bold]git:[/bold] ветка {git.get('branch') or '—'} · голова "
            f"{git.get('head') or '—'} · изменено {len(git.get('changed') or [])}",
            soft_wrap=True,
        )
        for path in (git.get("changed") or [])[:10]:
            console.print(f"  [yellow]M[/yellow] {path}", soft_wrap=True)
        for item in (git.get("commits") or [])[:5]:
            console.print(f"  [dim]{item.get('short', '')}[/dim] {item.get('message', '')}",
                          soft_wrap=True)
    else:
        console.print("[dim]git: проекта ещё нет под git — первый коммит его создаст[/dim]")
    agent = payload.get("agent")
    if agent:
        from factory.services import ide_agent as ia

        colour = "green" if agent.get("ok") else "yellow"
        console.print(f"[{colour}]{ia.as_line(agent)}[/{colour}]", soft_wrap=True)
        if agent.get("reply"):
            console.print(f"  [dim]{agent.get('reply')}[/dim]", soft_wrap=True)
        for step in agent.get("steps") or []:
            console.print(f"  [dim]{step.get('status', '')}[/dim] {step.get('path', '')} "
                          f"{step.get('note', '')}", soft_wrap=True)
        for line in agent.get("errors") or []:
            console.print(f"  [red]•[/red] {line}", soft_wrap=True)
    checks = payload.get("checks")
    if checks:
        lines = list(checks.get("errors") or []) + list(checks.get("wiring") or [])
        deep = checks.get("deep") or {}
        if lines:
            console.print(f"[red]Проверки: {len(lines)} замечаний[/red]")
            for line in lines[:10]:
                console.print(f"  [red]•[/red] {line}", soft_wrap=True)
        else:
            console.print(f"[green]Проверки зелёные ({checks.get('files', 0)} файлов)[/green]")
        if deep:
            mark = "зелёный" if deep.get("ok") else "красный"
            console.print(f"[dim]CI ({deep.get('kind', '?')}): {mark} — "
                          f"{str(deep.get('detail', ''))[:120]}[/dim]", soft_wrap=True)
    commit = payload.get("commit")
    if commit:
        if commit.get("created"):
            console.print(f"[green]Точка таймлайна:[/green] {commit.get('short', '')} "
                          f"{commit.get('message', '')}", soft_wrap=True)
        else:
            note = str(commit.get("detail", ""))
            console.print(f"[dim]Коммит не создан: {note}[/dim]", soft_wrap=True)
    preview = payload.get("preview") or {}
    if preview.get("url"):
        console.print(f"превью: {preview.get('url')}  ·  IDE: {payload.get('page_url')}",
                      soft_wrap=True)


@app.command("oneclick")
def oneclick_cmd(
    idea: str = typer.Argument("", help="Идея одной фразой — что строим"),
    idea_file: str = typer.Option("", "--idea-file", help="Файл с идеей"),
    project_id: str = typer.Option(
        "", "--project", "-p", help="Проект, по которому показать панель"
    ),
    enrich: bool = typer.Option(
        False, "--enrich", help="Уточнить набросок моделью (ждём не дольше таймаута)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Печатать всё в JSON"),
) -> None:
    """Один клик: суть, выгоды, черновик и панель «что осталось» (L98).

    Без инженерии: одна фраза — и видно, что человек получит, что уже готово и
    что осталось. Команда пишет черновик превью и набросок (как `sketch`), но
    сама забег не запускает: сборку начинает кнопка «Один клик» в кабинете
    (`POST /api/oneclick`). Без идеи печатает панель уже собранного проекта.
    """
    _log()
    from factory.services import first_paint, quickstart
    from factory.services import one_click as oc
    from factory.services import sketch as sk

    text = _user_idea_from(idea, idea_file).strip()
    pid = project_id or (quickstart.new_thread_id() if text else "")
    if not pid:
        console.print("[red]Нужна идея или --project: что показать?[/red]")
        raise typer.Exit(code=2)
    s = get_settings()
    sheet = None
    stored = False
    if text:
        llm = None
        if enrich:
            from factory.llm import LLMClient

            llm = LLMClient(s)
        sheet = sk.sketch_of(text, llm=llm)
        stored = first_paint.write_draft(s.workdir_root, pid, text, sketch=sheet) is not None
    panel = oc.checklist(s.workdir_root, pid, idea=text)
    payload: dict[str, Any] = {
        "project_id": pid,
        "idea": text,
        "sketch": sheet.as_dict() if sheet is not None else panel.get("sketch") or {},
        "draft": stored,
        "panel": panel,
        "included": oc.included(s),
        "preview_url": f"/preview/{pid}/",
        "ide_url": f"/ide/{pid}",
        "page_url": f"/done/{pid}",
        "note": (
            "сборку запускает кнопка «Один клик» в кабинете (POST /api/oneclick)"
            if text
            else ""
        ),
    }
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if sheet is not None:
        _print_sketch(sheet)
        console.print()
    _print_oneclick(payload)


def _print_oneclick(payload: dict[str, Any]) -> None:
    """Панель «всё включено» в консоли: шаги, ссылки и «что включено» (L98)."""
    panel = payload.get("panel") or {}
    if panel.get("error"):
        console.print(f"[red]{panel['error']}[/red]", soft_wrap=True)
        return
    console.print(f"[bold]{panel.get('summary') or ''}[/bold]", soft_wrap=True)
    console.print(
        f"[dim]{panel.get('percent', 0)}% пути · сделано "
        f"{len(panel.get('done') or [])} из {len(panel.get('steps') or [])}[/dim]"
    )
    for step in panel.get("steps") or []:
        mark = "[green]✓[/green]" if step.get("done") else "[yellow]→[/yellow]"
        console.print(f"  {mark} {step.get('title', '')}", soft_wrap=True)
        if step.get("note"):
            console.print(f"      [dim]{step['note']}[/dim]", soft_wrap=True)
        if step.get("hint"):
            console.print(f"      [cyan]{step['hint']}[/cyan]", soft_wrap=True)
    links = panel.get("links") or {}
    if links.get("preview"):
        console.print(f"\nпревью: {links['preview']}", soft_wrap=True)
    if links.get("ide"):
        console.print(f"IDE: {links['ide']}  ·  страница «готово»: "
                      f"{payload.get('page_url', '')}", soft_wrap=True)
    public = str(links.get("public") or "")
    if public:
        console.print(f"ссылка для людей: {public}", soft_wrap=True)
    items = payload.get("included") or []
    if items:
        console.print("\n[bold]Что включено[/bold]")
        for item in items:
            mark = "[green]✓[/green]" if item.get("on") else "[dim]—[/dim]"
            console.print(f"  {mark} {item.get('title', '')}", soft_wrap=True)
            console.print(f"      [dim]{item.get('note', '')}[/dim]", soft_wrap=True)
    if payload.get("note"):
        console.print(f"\n[dim]{payload['note']}[/dim]", soft_wrap=True)


def _parse_policy_spec(spec: str) -> tuple[str, dict[str, str]]:
    """`таблица:read=public,write=owner` → имя таблицы и правила (L99)."""
    name, _, tail = str(spec or "").partition(":")
    rules: dict[str, str] = {}
    for part in tail.replace(";", ",").split(","):
        key, _, value = part.partition("=")
        action = key.strip().lower()
        if action in ("read", "write") and value.strip():
            rules[action] = value.strip()
    return name.strip(), rules


def _parse_column_spec(spec: str) -> tuple[str, str, str]:
    """`таблица:поле:тип` → таблица, поле и тип (тип по умолчанию — `text`)."""
    parts = [item.strip() for item in str(spec or "").split(":")]
    if len(parts) < 2:
        return "", "", ""
    kind = parts[2] if len(parts) > 2 and parts[2] else "text"
    return parts[0], parts[1], kind


def _parse_row_spec(spec: str) -> tuple[str, dict[str, str]]:
    """`таблица:поле=значение,поле=значение` → таблица и значения строки (L99)."""
    name, _, tail = str(spec or "").partition(":")
    values: dict[str, str] = {}
    for part in tail.replace(";", ",").split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            values[key.strip()] = value.strip()
    return name.strip(), values


@app.command("db")
def db_cmd(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    table: str = typer.Option("", "--table", "-t", help="Показать строки этой таблицы"),
    limit: int = typer.Option(20, "--limit", "-l", help="Сколько строк показать"),
    policy: list[str] = typer.Option(
        [], "--policy", help="Правило доступа: ТАБЛИЦА:read=public,write=owner"
    ),
    add_column: list[str] = typer.Option(
        [], "--add-column", help="Миграция: ТАБЛИЦА:ПОЛЕ:ТИП"
    ),
    insert: list[str] = typer.Option(
        [], "--insert", help="Строка: ТАБЛИЦА:поле=значение,поле=значение"
    ),
    delete: list[str] = typer.Option([], "--delete", help="Удалить строку: ТАБЛИЦА:ID"),
    as_json: bool = typer.Option(False, "--json", help="Печатать всё в JSON"),
) -> None:
    """Консоль данных продукта: таблицы, строки, политики и миграция (L99).

    Та же консоль, что открывается в браузере по `/db/<project_id>`: где лежит
    база продукта, какие в ней таблицы и сколько строк, какие правила доступа
    заданы и что получилось после правки. Политики пишутся в продукт
    (`data/policies.json` и `app/policies.py`), миграция — в базу и в `SCHEMA`.
    """
    _log()
    from factory.services import data_console as dc

    s = get_settings()
    panel = dc.console(s.workdir_root, project_id)
    payload: dict[str, Any] = {
        "project_id": project_id,
        "console": panel,
        "page_url": f"/db/{project_id}",
    }
    if table:
        payload["rows"] = dc.rows(s.workdir_root, project_id, table, limit=limit)
    applied: list[dict[str, Any]] = []
    for spec in policy:
        name, rules = _parse_policy_spec(spec)
        applied.append(
            dc.set_policy(
                s.workdir_root, project_id, name,
                read=rules.get("read", ""), write=rules.get("write", ""),
            )
        )
    for spec in add_column:
        name, column, kind = _parse_column_spec(spec)
        applied.append(
            dc.add_column(s.workdir_root, project_id, name, column, kind=kind),
        )
    for spec in insert:
        name, values = _parse_row_spec(spec)
        applied.append(dc.insert(s.workdir_root, project_id, name, values))
    for spec in delete:
        name, _, raw_id = str(spec or "").partition(":")
        applied.append(dc.delete_row(s.workdir_root, project_id, name, raw_id))
    if applied:
        payload["applied"] = applied
        payload["console"] = dc.console(s.workdir_root, project_id)
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    _print_db(payload)


def _print_db(payload: dict[str, Any]) -> None:
    """Консоль данных в терминале: таблицы, строки и что применилось (L99)."""
    from factory.services import data_console as dc

    panel = payload.get("console") or {}
    console.print(f"[bold]{dc.as_line(panel)}[/bold]", soft_wrap=True)
    for note in (panel.get("note"), panel.get("error")):
        if note:
            console.print(f"[yellow]{note}[/yellow]", soft_wrap=True)
    items = panel.get("tables") or []
    if items:
        table = Table(title=f"Таблицы продукта: {payload.get('project_id', '')}")
        table.add_column("Таблица")
        table.add_column("Строк", justify="right")
        table.add_column("Колонок", justify="right")
        table.add_column("Чтение")
        table.add_column("Запись")
        for item in items:
            rules = item.get("policy") or {}
            table.add_row(
                str(item.get("name", "")),
                str(item.get("rows", 0)),
                str(len(item.get("columns") or [])),
                str(rules.get("read", "")),
                str(rules.get("write", "")),
            )
        console.print(table)
    else:
        console.print("[yellow]В базе продукта нет таблиц[/yellow]")
    shown = payload.get("rows")
    if shown:
        if not shown.get("ok"):
            console.print(f"[red]{shown.get('error', '')}[/red]", soft_wrap=True)
        else:
            console.print(
                f"[bold]{shown.get('table')}[/bold]: строк {len(shown.get('rows') or [])} "
                f"из {shown.get('total', 0)}"
                + (" · только чтение" if shown.get("readonly") else ""),
                soft_wrap=True,
            )
            columns = shown.get("columns") or []
            rows_table = Table(title=f"Строки: {shown.get('table')}")
            for name in columns:
                rows_table.add_column(str(name))
            for row in (shown.get("rows") or [])[:20]:
                rows_table.add_row(*[str(row.get(name, "—")) for name in columns])
            console.print(rows_table)
    for item in payload.get("applied") or []:
        ok = bool(item.get("ok"))
        mark = "[green]✓[/green]" if ok else "[red]✗[/red]"
        detail = item.get("error") or item.get("note") or ""
        if item.get("table") and not detail:
            detail = f"{item.get('table')}: {item.get('policy') or item.get('sql') or ''}"
        console.print(f"  {mark} {detail}", soft_wrap=True)


def _pilot_spec(all_gates: bool, ai: list[str], human: list[str]) -> str:
    """Собрать спек пилота гейтов из флагов CLI (L101)."""
    parts: list[str] = []
    if all_gates:
        parts.append("all")
    for flag, side in ((ai, "ai"), (human, "human")):
        names = [item.strip() for raw in flag for item in str(raw).split(",") if item.strip()]
        if names:
            parts.append(f"{side}:{','.join(names)}")
    return ";".join(parts)


@app.command("pilot")
def pilot_cmd(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    all_gates: bool = typer.Option(False, "--all", help="Все гейты, что можно, — ИИ"),
    none: bool = typer.Option(False, "--none", help="Снять пилот: все гейты человеку"),
    ai: list[str] = typer.Option(
        [], "--ai", help="Гейты ИИ: idea_approval,design_approval",
    ),
    human: list[str] = typer.Option(
        [], "--human", help="Гейты человеку: spend_approval",
    ),
    show: bool = typer.Option(False, "--show", help="Только показать политику проекта"),
    as_json: bool = typer.Option(False, "--json", help="Печатать всё в JSON"),
) -> None:
    """Выборочный пилот гейтов: что решает ИИ, а что человек (L101).

    Владелец в начале говорит, какие гейты он оставляет себе, а какие передаёт ИИ:
    `--all` (всё, что можно, — ИИ), `--ai …` и `--human …` (выборочно),
    `--none` (снять пилот). Публичные коммуникации с клиентами (раздел 0в)
    не отдаются ИИ никогда: такой гейт всё равно ждёт человека.
    """
    _log()
    from factory.services import gate_pilot as gp

    s = get_settings()
    spec = _pilot_spec(all_gates, ai, human)
    if none:
        panel = gp.clear_policy(s.gates_dir, project_id)
    elif spec and not show:
        panel = gp.set_policy(s.gates_dir, project_id, spec)
    else:
        panel = gp.payload(s.gates_dir, project_id, default=s.gate_pilot)
    payload: dict[str, Any] = {"project_id": project_id, "pilot": panel}
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        if not panel.get("ok"):
            raise typer.Exit(1)
        return
    _print_pilot(payload)
    if not panel.get("ok"):
        raise typer.Exit(1)


def _print_pilot(payload: dict[str, Any]) -> None:
    """Пилот гейтов в терминале: кто что решает и откуда политика (L101)."""
    from factory.services import gate_pilot as gp

    panel = payload.get("pilot") or {}
    console.print(f"[bold]{gp.as_line(panel)}[/bold]", soft_wrap=True)
    if panel.get("source"):
        console.print(
            f"[dim]источник: {panel.get('source')} · спек: {panel.get('spec') or '—'}[/dim]",
            soft_wrap=True,
        )
    if panel.get("note"):
        console.print(f"[yellow]{panel.get('note')}[/yellow]", soft_wrap=True)
    known = panel.get("known") or []
    if not known:
        return
    ai_gates = set(panel.get("ai_gates") or [])
    always = set(panel.get("always_human") or [])
    table = Table(title=f"Гейты проекта {payload.get('project_id', '')}")
    table.add_column("Гейт")
    table.add_column("Решает")
    for name in known:
        if name in ai_gates:
            side = "ИИ"
        elif name in always:
            side = "человек (всегда)"
        else:
            side = "человек"
        table.add_row(str(name), side)
    console.print(table)


def _print_timeline(items: list[Any]) -> None:
    """Таймлайн продукта: коммит, когда, сообщение."""
    if not items:
        console.print("[yellow]Таймлайн пуст — коммитов пока нет[/yellow]")
        return
    table = Table(title="Таймлайн продукта")
    table.add_column("#", justify="right")
    table.add_column("Коммит")
    table.add_column("Когда")
    table.add_column("Сообщение")
    for item in items:
        table.add_row(str(item.revision), item.short, item.when[:19], item.message)
    console.print(table)


# ------------------------------------------------------------------ complexity

@app.command("complexity")
def complexity(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    as_json: bool = typer.Option(False, "--json", help="Печатать замер в JSON"),
) -> None:
    """Сложность продукта по фактам кода: модули, связи между ними, сквозные сценарии.

    Зелёные `test_spec` мерой сложности не являются: лендинг из одного файла с
    двадцатью проверками `test -f index.html` выглядит так же успешно, как
    продукт из двадцати модулей. Здесь считаются модули продукта, связи между
    ними (импорты), нарушенные контракты и e2e-сценарии. Код возврата: 0 —
    сложность подтверждена, 1 — нет, 2 — каталога проекта нет.
    """
    _log()
    from factory.services.complexity import measure_complexity

    s = get_settings()
    workdir = Path(s.workdir_root) / project_id
    if not workdir.is_dir():
        console.print(f"[red]Нет каталога проекта: {workdir}[/red]")
        raise typer.Exit(code=2)
    report = measure_complexity(workdir)
    if as_json:
        typer.echo(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        # soft_wrap: строку замера видно целиком (rich иначе рвёт её по ширине окна,
        # и «сложность подтверждена» перестаёт грепаться в выводе команды).
        console.print(f"\n[bold]Сложность продукта {project_id}[/bold]")
        console.print(report.as_line(), soft_wrap=True)
        for note in report.notes:
            console.print(f"[dim]• {note}[/dim]", soft_wrap=True)
    if not report.confirmed:
        raise typer.Exit(code=1)


# ------------------------------------------------------------------ promo

def _promo_spec_for(project_id: str, workdir: Path, *, handles: str = "") -> PromoProfile | None:
    """Спецификация канала: из `promo/video_promo.json`, иначе из `pitch.json`.

    Сам граф сюда не зовём: команда должна работать и тогда, когда потока в
    чекпоинтах уже нет, а артефакты проекта на диске остались.
    """
    from dataclasses import replace

    from factory.services.video_promo import (
        build_profile,
        parse_handles,
        profile_from_dict,
        read_promo,
    )

    merged = parse_handles(handles)
    saved = read_promo(workdir).get("spec")
    if isinstance(saved, dict) and saved.get("profile_id"):
        spec = profile_from_dict(saved)
        return replace(spec, handles=tuple(merged.items())) if merged else spec
    try:
        pitch = json.loads((workdir / "pitch.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pitch = {}
    if not isinstance(pitch, dict) or not pitch:
        return None
    return build_profile(project_id, pitch=pitch, handles=merged)


def _promo_status(ok: bool, dry_run: bool, done: str, planned: str = "") -> str:
    """Статус шага: сухой прогон не имеет права называться сделанным."""
    if not ok:
        return "failed"
    if dry_run:
        return planned or f"{done}_planned"
    return done


def _print_promo_run(step: str, run: Any, *, note: str = "") -> None:
    mark = "OK" if run.ok else "FAIL"
    tail = f" · {note}" if note else ""
    console.print(f"[bold]{mark}[/bold] {step}: {' '.join(run.command[1:])}{tail}", soft_wrap=True)
    if run.output:
        console.print(run.output[-1200:], soft_wrap=True)


@app.command("promo")
def promo(
    project_id: str = typer.Argument(..., help="ID проекта (папка в workdir_root)"),
    create: bool = typer.Option(False, "--create", help="Завести канал продукта в aicon"),
    render: bool = typer.Option(False, "--render", help="Собрать ролик (минуты: TTS + FFmpeg)"),
    enqueue: bool = typer.Option(False, "--enqueue", help="Поставить ролик в очередь публикаций"),
    metrics: bool = typer.Option(False, "--metrics", help="Показать, что aicon намерил (L57)"),
    link: list[str] = typer.Option(
        None, "--link", help="Вписать ссылку на пост: <id>=<url> (флаг можно повторять)",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Показать команды, ничего не запускать"),
    as_json: bool = typer.Option(False, "--json", help="Печатать состояние в JSON"),
) -> None:
    """Промо-ролик продукта через aicon: канал → рендер → очередь → метрики.

    Ничего не публикуется: `publish.auto_publish` в aicon выключен, кнопку
    «Опубликовать» жмёт человек. Без `FACTORY_AICON_DIR` мост молчит. Код
    возврата: 0 — шаг прошёл, 1 — шаг не прошёл, 2 — нет каталога проекта или
    не задан каталог aicon.

    `--metrics` только читает `state/profiles/<id>/metrics.json` (снимки делает
    сам aicon), `--link <id>=<url>` дописывает ссылку на пост в `links.json`
    aicon: без неё `analysis.metrics` не находит окна съёма.
    """
    _log()
    from factory.services import video_promo as vp

    s = get_settings()
    workdir = vp.project_dir(s.workdir_root, project_id)
    if not workdir.is_dir():
        console.print(f"[red]Нет каталога проекта: {workdir}[/red]")
        raise typer.Exit(code=2)

    aicon_dir = str(getattr(s, "aicon_dir", "") or "").strip()
    if not aicon_dir:
        console.print(
            "[red]Не задан FACTORY_AICON_DIR — мост к aicon выключен.[/red]\n"
            "[dim]Каталог соседнего проекта: FACTORY_AICON_DIR=~/Downloads/aicon[/dim]",
            soft_wrap=True,
        )
        raise typer.Exit(code=2)
    python = str(getattr(s, "aicon_python", "") or "").strip()

    spec = _promo_spec_for(
        project_id, workdir, handles=str(getattr(s, "aicon_handles", "") or ""),
    )
    if spec is None:
        console.print(
            f"[red]Не из чего собрать канал: нет {vp.PROMO_DIR}/{vp.PROMO_FILE} и pitch.json[/red]",
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    state = vp.read_promo(workdir)
    if not state.get("spec"):
        vp.request_promo(workdir, spec)
        state = vp.read_promo(workdir)
    state["profile"] = spec.profile_id
    state["gaps"] = spec.missing()

    failed = 0
    if create:
        run = vp.create_channel(
            spec,
            aicon_dir=aicon_dir,
            python=python,
            timeout=s.aicon_create_timeout_seconds,
            dry_run=dry_run,
        )
        state.update(
            {
                "status": _promo_status(run.ok, dry_run, "profile_created", "profile_planned"),
                "create": run.as_dict(),
            },
        )
        _print_promo_run("канал", run)
        failed += 0 if run.ok else 1
    if render and not failed:
        run = vp.render_video(
            spec.profile_id,
            aicon_dir=aicon_dir,
            python=python,
            timeout=s.aicon_render_timeout_seconds,
            dry_run=dry_run,
        )
        manifest = vp.latest_manifest(aicon_dir, spec.profile_id) if not dry_run else None
        compose = vp.compose_summary(vp.read_manifest(manifest)) if manifest else {}
        # Код 2 у run_slot — «нечего делать» (очередь уже полна), это не поломка.
        empty = run.code == 2 and not dry_run
        ok = run.ok or empty
        state.update(
            {
                "status": _promo_status(ok, dry_run, "rendered"),
                "render": run.as_dict(),
                "compose": compose,
                "manifest": str(manifest or ""),
            },
        )
        _print_promo_run(
            "ролик", run, note="очередь уже полна — рендер пропущен" if empty else "",
        )
        failed += 0 if ok else 1
    if enqueue and not failed:
        target = Path(str(state.get("manifest") or "")) if state.get("manifest") else None
        if target is None or not target.is_file():
            target = vp.latest_manifest(aicon_dir, spec.profile_id)
        if target is None:
            console.print("[red]Готового ролика нет: сначала `factory promo <id> --render`[/red]")
            raise typer.Exit(code=1)
        run = vp.enqueue(
            spec.profile_id,
            target,
            aicon_dir=aicon_dir,
            python=python,
            timeout=s.aicon_enqueue_timeout_seconds,
            dry_run=dry_run,
        )
        state.update(
            {
                "status": _promo_status(run.ok, dry_run, "enqueued"),
                "enqueue": run.as_dict(),
                "enqueued": target.parent.parent.name if run.ok else "",
            },
        )
        _print_promo_run("очередь", run)
        failed += 0 if run.ok else 1

    if link:
        pairs: dict[str, str] = {}
        for raw in link:
            key, _, url = str(raw).partition("=")
            if not key.strip() or not url.strip():
                console.print(
                    f"[red]--link ждёт <id пункта>=<url>, а получилось {raw!r}[/red]",
                    soft_wrap=True,
                )
                raise typer.Exit(code=1)
            pairs[key.strip()] = url.strip()
        links_path = vp.write_links(aicon_dir, spec.profile_id, pairs)
        state["links"] = vp.read_links(aicon_dir, spec.profile_id)
        console.print(f"[bold]OK[/bold] ссылки вписаны: {links_path}", soft_wrap=True)
    if metrics:
        summary = vp.metrics_summary(aicon_dir, spec.profile_id)
        state["metrics"] = summary
        if not as_json:
            console.print(vp.metrics_line(summary), soft_wrap=True)
            missing = summary.get("missing_links") or []
            if missing:
                console.print(
                    "[yellow]Без ссылки на пост окна не снимаются: "
                    f"{', '.join(str(k) for k in missing[:5])} — "
                    "впиши `factory promo <проект> --link <id>=<url>`[/yellow]",
                    soft_wrap=True,
                )

    path = vp.write_promo(workdir, state)
    if as_json:
        typer.echo(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        console.print(f"\n[bold]Промо-ролик {project_id}[/bold]")
        console.print(vp.promo_line(state), soft_wrap=True)
        console.print(f"[dim]{path}[/dim]", soft_wrap=True)
        if not spec.ready:
            console.print(
                "[yellow]Канал не готов: aicon оставит его выключенным, пока не заполнено: "
                f"{', '.join(spec.missing())}[/yellow]",
                soft_wrap=True,
            )
    if failed:
        raise typer.Exit(code=1)


# ------------------------------------------------------------------ mail-test

@app.command("mail-test")
def mail_test(
    to: str = typer.Option("", "--to", "-t", help="Кому отправить тестовое письмо"),
    probe_only: bool = typer.Option(
        False, "--probe-only", help="Только проверить SMTP-порт, письмо не отправлять"
    ),
    login_only: bool = typer.Option(
        False,
        "--login-only",
        help="Проверить логин в SMTP (пароль приложения) без отправки письма",
    ),
    as_json: bool = typer.Option(False, "--json", help="Печатать результат в JSON"),
    all_accounts: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Проверить все ящики пула (env + data/mail_accounts.json)",
    ),
) -> None:
    """Живая проверка почтового ящика: доходит ли письмо (или хотя бы порт).

    Единственный шаг проспектинга, который не проверяется на моках. Сначала
    TCP-проверка порта (хостинги часто блокируют 25/465/587 и при этом
    переменные окружения выглядят здоровыми), затем реальное письмо через
    `services/mail.py`. Код возврата: 0 — письмо ушло (или порт доступен при
    `--probe-only`), 1 — нет.

    `--all` проверяет весь пул отправителей: основной ящик из переменных
    окружения и реестр `data/mail_accounts.json` — так видно, какие из
    нескольких ящиков реально живые, до того как ротация начнёт письма.

    `--login-only` — средний уровень: `AUTH` + `NOOP`, без письма. Пароль
    приложения иначе проверяется только реальной отправкой, а её не хочется
    тратить на «правильно ли заполнен реестр».
    """
    _log()
    settings = get_settings()
    target = (to or str(getattr(settings, "publish_email_to", "") or "")).strip()
    if all_accounts:
        result, code = _mail_test_all(
            settings, target=target, probe_only=probe_only, login_only=login_only,
        )
    else:
        from factory.services.mail import MailConfig

        result, code = _mail_test_one(
            MailConfig.from_settings(settings),
            target=target, probe_only=probe_only, login_only=login_only,
        )
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    elif all_accounts:
        console.print(f"\n[bold]Проверка пула ящиков[/bold] ({len(result['accounts'])} шт.)")
        for row in result["accounts"]:
            _print_mail_test(row)
    else:
        _print_mail_test(result)
    if code:
        raise typer.Exit(code=1)


def _mail_test_one(
    cfg, *, target: str, probe_only: bool, login_only: bool = False,
) -> tuple[dict, int]:
    """Проверка одного ящика: порт, логин, затем (если можно) письмо.

    Пробу берём у `probe_transport`, а не у `probe_smtp`: у ящика с ключом
    почтового API (HTTPS) хост и порт пустые, и `probe_smtp` честно сказал бы
    «SMTP не настроен» про полностью рабочий ящик.
    """
    from factory.services.mail import check_login, probe_transport, send_message

    probe = probe_transport(cfg, timeout_seconds=min(5.0, cfg.timeout_seconds))
    result: dict = {"from": cfg.sender, "probe": probe}
    code = 0 if probe.get("reachable") else 1
    if probe.get("reachable") and login_only:
        logged = check_login(cfg)
        result["login"] = logged
        code = 0 if logged.get("ok") else 1
    elif probe.get("reachable") and not probe_only:
        if not target:
            result["error"] = (
                "не указан адресат: передайте --to или задайте FACTORY_PUBLISH_EMAIL_TO"
            )
            code = 1
        else:
            sent = send_message(
                cfg,
                to=target,
                subject="Проверка почтового ящика фабрики",
                body=(
                    "Это тестовое письмо от AI Project Factory.\n"
                    "Если вы его видите, ящик настроен верно и письма предприятиям уйдут."
                ),
            )
            result["send"] = sent
            result["to"] = target
            code = 0 if sent.get("ok") else 1
    return result, code


def _mail_test_all(
    settings, *, target: str, probe_only: bool, login_only: bool = False,
) -> tuple[dict, int]:
    """Проверка всех ящиков пула. Код 0 — только если живы все."""
    from factory.services.mail import MailPool

    pool = MailPool.from_settings(settings)
    accounts = list(pool.accounts)
    if not accounts:
        return {
            "accounts": [],
            "senders": [],
            "error": "в пуле нет ни одного настроенного ящика",
        }, 1
    rows: list[dict] = []
    code = 0
    for cfg in accounts:
        row, row_code = _mail_test_one(
            cfg, target=target, probe_only=probe_only, login_only=login_only,
        )
        rows.append(row)
        code = max(code, row_code)
    return {"accounts": rows, "senders": pool.senders, "to": target}, code


# ------------------------------------------------------------------ helpers

def _print_mail_test(result: dict) -> None:
    """Вывод `factory mail-test`: что именно проверили и что из этого вышло."""
    from factory.services.mail import API_PROVIDERS

    probe = result.get("probe") or {}
    transport = str(probe.get("transport") or "")
    console.print("\n[bold]Проверка почтового ящика[/bold]")
    if result.get("from"):
        console.print(f"[dim]Отправитель: {result['from']}[/dim]")
    if not probe.get("configured"):
        console.print(f"[red]SMTP не настроен:[/red] {probe.get('detail', '')}")
        console.print(
            "[dim]Нужны FACTORY_PUBLISH_EMAIL_SMTP_HOST и FACTORY_PUBLISH_EMAIL_FROM "
            "(обычно ещё USER/PASSWORD и PORT).[/dim]"
        )
        console.print(
            "[dim]Либо ключ почтового API по HTTPS (443 вместо 587): "
            "FACTORY_MAIL_API_KEY (+ FACTORY_MAIL_API_SECRET для Mailjet).[/dim]"
        )
    elif transport in API_PROVIDERS:
        mark = "[green]доступен[/green]" if probe.get("reachable") else "[red]недоступен[/red]"
        console.print(f"Почтовый API {transport} (HTTPS) — {mark}")
        if probe.get("detail"):
            console.print(f"[dim]{probe['detail']}[/dim]")
    else:
        mark = "[green]доступен[/green]" if probe.get("reachable") else "[red]недоступен[/red]"
        console.print(f"Порт {probe.get('host')}:{probe.get('port')} — {mark}")
        if not probe.get("reachable"):
            console.print(f"[yellow]{probe.get('detail', '')}[/yellow]")
    logged = result.get("login")
    if logged:
        if logged.get("ok") and logged.get("kind") == "api":
            console.print(
                f"[green]Ключ принят[/green] ({logged.get('transport')}, HTTPS) — "
                "отдельного логина у почтового API нет, письмо не отправлялось"
            )
        elif logged.get("ok"):
            console.print(
                f"[green]Логин принят[/green] (порт {logged.get('port')}, "
                f"режим {logged.get('mode')}) — письмо не отправлялось"
            )
        else:
            console.print(f"[red]Логин отклонён:[/red] {logged.get('error', '')}")
    sent = result.get("send")
    if sent:
        if sent.get("ok") and sent.get("transport") in API_PROVIDERS:
            console.print(
                f"[green]Письмо отправлено[/green] на {result.get('to', '')} "
                f"(через {sent.get('transport')} по HTTPS, попыток {sent.get('attempts')})"
            )
            console.print(f"[dim]Message-ID: {sent.get('message_id', '')}[/dim]")
        elif sent.get("ok"):
            console.print(
                f"[green]Письмо отправлено[/green] на {result.get('to', '')} "
                f"(порт {sent.get('port')}, режим {sent.get('mode')}, "
                f"попыток {sent.get('attempts')})"
            )
            console.print(f"[dim]Message-ID: {sent.get('message_id', '')}[/dim]")
        else:
            console.print(f"[red]Письмо не отправлено:[/red] {sent.get('error', '')}")
    if result.get("error"):
        console.print(f"[red]{result['error']}[/red]")


def _channel_of(lead: dict) -> str:
    """Канал связи лида — та же логика, что в `Lead.contact_channel`."""
    if lead.get("email"):
        return "email"
    if lead.get("website"):
        return "website_form"
    if lead.get("phone"):
        return "phone"
    return "none"


def _print_blocked_gate(g: FactoryGraph, state: dict) -> None:
    """Поток стоит на нерешённом гейте эскалации — сказать это владельцу (L38).

    До этого `factory resume` при pending-гейте молча прогонял раунд
    верификации и печатал то же состояние: владелец видел «escalated» и не
    понимал, что от него ждут решения по конкретному гейту.
    """
    gate_id = state.get("verification_gate_id") or ""
    gate = g.gates.load(gate_id) if gate_id else None
    if gate is None or gate.status.value != "pending":
        return
    console.print(
        f"\n[yellow]Поток ждёт решения владельца по гейту {gate.gate_id}[/yellow]\n"
        f"  причина: {gate.description[:200]}\n"
        f"  решить:  factory gate decide {gate.gate_id} --approve "
        f"(или --reject), затем снова factory resume"
    )


def _release_next_step(rel: dict) -> str:
    """Что владельцу сделать дальше, чтобы продукт вышел в свет (L58)."""
    reason = str(rel.get("reason") or "").lower()
    gate_id = str(rel.get("gate_id") or "")
    if "решения владельца" in reason and gate_id:
        return (
            f"одобрите гейт публикации (`factory gate decide {gate_id} --approve "
            "--unlock publish:<платформа>`) и снова `factory resume`"
        )
    if "dry-run" in reason or "токена хостинга" in reason:
        return (
            "впишите токен хостинга в `.env` (FACTORY_NETLIFY_TOKEN / "
            "FACTORY_VERCEL_TOKEN / FACTORY_RENDER_API_KEY / FACTORY_HF_TOKEN) "
            "и снова `factory resume`"
        )
    if "деплой пропущен" in reason or "верификац" in reason:
        return "прогоните `factory deploy <project_id>` и снова `factory resume`"
    return "устраните причину и снова `factory resume`"


def _print_release_stop(state: dict) -> None:
    """Поток остановлен без выхода в свет — сказать владельцу, что мешает (L58)."""
    rel = state.get("release") or {}
    if state.get("phase") != "awaiting_release" or not rel:
        return
    console.print(
        f"\n[yellow]⏳ Продукт ещё НЕ в свете — конвейер остановлен.[/yellow]\n"
        f"  причина: {release_line(rel)}\n"
        f"  дальше: {_release_next_step(rel)}"
    )


def _print_state(state: dict) -> None:
    phase = state.get("phase", "?")
    console.print(f"\n[bold cyan]Фаза: {phase}[/bold cyan]")
    if state.get("release"):
        console.print(f"В свете: {release_line(state['release'])}")
    if state.get("idea_source") == "owner":
        console.print("[dim]Режим идеи: своя идея владельца[/dim]")
    ps = state.get("project_state")
    if ps:
        tasks = ps.get("tasks", {})
        done = sum(1 for r in tasks.values() if r.get("status") == "done")
        console.print(f"Прогресс: [green]{done}[/green]/{len(tasks)} задач done "
                      f"(pct={ps.get('overall_progress_pct')})")
        for tid, run in list(tasks.items())[:5]:
            console.print(
                f"  {tid}: {run.get('status')} {run.get('test_result', '')} "
                f"{run.get('notes', '')[:40]}"
            )
    if state.get("plan_escalated"):
        console.print(f"[red]Планирование эскалировано: {state['plan_escalated']}[/red]")
    if state.get("errors"):
        console.print(f"[red]Ошибки: {state['errors'][-3:]}[/red]")
    if state.get("latest_report"):
        console.print(f"[dim]{state['latest_report']}[/dim]")


def _print_dce_report(report: DceReport) -> None:
    """Отчёт приёмки макета: вердикт, гейты по экранам, состояния, дефекты."""
    styles = {"pass": "green", "fail": "red", "error": "yellow"}
    verdict = styles.get(report.verdict, "yellow")
    console.print(f"[bold {verdict}]{report.verdict}[/bold {verdict}] — {report.summary_line()}")
    if report.reason:
        console.print(f"причина: {report.reason}")
    if report.gates:
        table = Table("гейт", "экран", "статус", "дефекты")
        for gate in report.gates:
            status = f"[{styles.get(gate.status, 'yellow')}]{gate.status}[/]"
            if gate.blame:
                status += f" [dim]blame={gate.blame}[/dim]"
            table.add_row(gate.gate, gate.screen or "-", status, str(len(gate.defects)))
        console.print(table)
    for gate in report.first_defects(limit=10):
        console.print(f"[red]{gate.gate}[/red] {gate.screen}")
        for defect in gate.defects[:5]:
            console.print(f"  [dim]{defect.pointer}[/dim] — {defect.message[:300]}")
    if report.states:
        console.print("[bold]Состояния[/bold]")
        for state in report.states:
            status = f"[{styles.get(state.status, 'yellow')}]{state.status}[/]"
            source = f" [dim]{state.source}[/dim]" if state.source else ""
            console.print(f"  {state.state_id}: {status}{source}")
            for defect in state.defects[:3]:
                console.print(f"    [dim]{defect.pointer}[/dim] — {defect.message[:300]}")
    if report.build_issues:
        console.print("[bold]Замечания сборки[/bold]")
        for issue in report.build_issues[:10]:
            console.print(f"  [yellow]![/yellow] {issue[:300]}")
    if report.report_path:
        console.print(f"[dim]отчёт: {report.report_path}[/dim]")


def _print_gates(g: FactoryGraph) -> None:
    pending = g.gates.list_gates()
    if pending:
        console.print("\n[bold]Открытые гейты:[/bold]")
        for gate in pending:
            if gate.status.value == "pending":
                console.print(
                    f"  • {gate.gate_id} ({gate.gate_type.value}): {gate.description[:70]}"
                )


# ------------------------------------------------- GitHub sync и свой домен (L90)


@github_app.command("status")
def github_status_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Настроен ли GitHub sync (без сети и без секретов)."""
    from factory.services import github_sync

    view = github_sync.status(get_settings())
    if as_json:
        console.print_json(json.dumps(view, ensure_ascii=False))
        return
    if not view["configured"]:
        console.print(
            "[yellow]GitHub sync выключен[/yellow]: задайте FACTORY_GITHUB_TOKEN "
            "(scope repo) — фабрика сама заведёт репозиторий продукта и запушит ветку."
        )
        return
    owner = view["owner"] or "владелец токена"
    kind = "приватный" if view["private"] else "публичный"
    console.print(
        f"[bold]GitHub[/bold]: токен SET, владелец {owner}, "
        f"репозиторий {kind}, ветка {view['branch']}"
    )


@github_app.command("sync")
def github_sync_cmd(
    project_id: str = typer.Argument(..., help="Идентификатор проекта"),
    name: str = typer.Option(
        "", "--name", help="Имя репозитория (по умолчанию — слаг проекта)",
    ),
    private: bool = typer.Option(True, "--private/--public", help="Приватный репозиторий"),
    branch: str = typer.Option("", "--branch", help="Ветка (по умолчанию main)"),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Завести репозиторий продукта у GitHub и запушить его код (L90)."""
    from factory.services import github_sync

    settings = get_settings()
    result = github_sync.sync(
        settings, Path(settings.workdir_root) / project_id, project_id,
        name=name, private=private, branch=branch,
    )
    if as_json:
        console.print_json(json.dumps(result.as_dict(), ensure_ascii=False))
        return
    color = "green" if result.ok else "yellow"
    console.print(f"[{color}]{result.as_line()}[/{color}]")
    if result.ok and result.html_url:
        console.print(f"[dim]{result.html_url}[/dim]")


@domain_app.command("status")
def domain_status_cmd(
    project_id: str = typer.Argument("", help="Проект (пусто — все привязанные домены)"),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Какой домен привязан и что умеет площадка (L90)."""
    from factory.services import custom_domain

    view = custom_domain.status(get_settings(), project_id)
    if as_json:
        console.print_json(json.dumps(view, ensure_ascii=False))
        return
    plat = view["platform"] or "площадка не задана"
    tok = "токен SET" if view["configured"] else "токена нет (dry-run)"
    console.print(f"[bold]Домены[/bold]: площадка {plat}, {tok} — {view['path']}")
    for pid, record in view["domains"].items():
        console.print(f"  {pid}: {record['url']} ({record['platform'] or '?'})")
    if not view["domains"]:
        console.print(
            "[dim]Привязанных доменов пока нет: "
            "`factory domain attach <проект> example.com`[/dim]"
        )


@domain_app.command("attach")
def domain_attach_cmd(
    project_id: str = typer.Argument(..., help="Идентификатор проекта"),
    domain: str = typer.Argument(..., help="Домен: example.com"),
    platform: str = typer.Option(
        "", "--platform", help="vercel|netlify (пусто — по токенам)",
    ),
    target: str = typer.Option("", "--target", help="Куда направить www (CNAME)"),
    as_json: bool = typer.Option(False, "--json", help="Машинный вывод"),
) -> None:
    """Привязать свой домен к продукту и показать DNS-записи (L90)."""
    from factory.services import custom_domain

    result = custom_domain.attach(
        get_settings(), project_id, domain, platform=platform, target=target,
    )
    if as_json:
        console.print_json(json.dumps(result.as_dict(), ensure_ascii=False))
        return
    color = "green" if result.ok else "yellow"
    console.print(f"[{color}]{result.as_line()}[/{color}]")
    for record in result.dns:
        console.print(f"  {record['type']} {record['name']} -> {record['value']}")


if __name__ == "__main__":
    app()
