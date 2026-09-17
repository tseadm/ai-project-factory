"""CLI фабрики (Typer).

Команды:
  factory run         — запустить новый поток (идея -> ... -> отчёт)
  factory resume      — продолжить остановленный поток (после решения гейта)
  factory status      — показать состояние потока/гейтов
  factory gate list   — список гейтов
  factory gate decide — принять решение по гейту (approve/reject)
  factory demo        — полный прогон с auto-approve (только dev/demo)
  factory listen      — интерактивная команда-гейт (ввод решения в консоли)
  factory signals     — собрать реальные сигналы трендов (HackerNews/GitHub)
  factory deploy      — деплой проекта на free-tier хостинг (dry-run без токена)
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from factory.config import get_settings
from factory.graph.builder import FactoryGraph, create_factory_graph
from factory.logging_setup import setup_logging

app = typer.Typer(help="AI Project Factory — мультиагентная фабрика цифровых продуктов.")
gate_app = typer.Typer(help="Гейты (human-in-the-loop).")
app.add_typer(gate_app, name="gate")

console = Console()


def _log() -> None:
    setup_logging("INFO")


def _graph() -> FactoryGraph:
    _log()
    return create_factory_graph()


# ------------------------------------------------------------------ run

@app.command()
def run(
    thread_id: str = typer.Option("default", "--thread", "-t", help="ID потока (thread) для чекпоинтов"),
    brief: str = typer.Option("", "--brief", "-b", help="Бриф для Idea Scout"),
) -> None:
    """Запустить новый поток: ideation -> ... -> reporting."""
    g = _graph()
    try:
        console.print(f"[bold]Запуск потока [cyan]{thread_id}[/cyan] (backend={g.settings.llm_backend})[/bold]")
        out = g.run(thread_id, initial={"project_id": thread_id, "thread_id": thread_id, "brief": brief})
        _print_state(out)
        if out.get("idea_gate_id"):
            console.print(
                "\n[yellow]⏳ Гейт идеи создан. Решение: `factory gate list` / `factory gate decide`[/yellow]"
            )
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
) -> None:
    """Принять решение по гейту (human-in-the-loop)."""
    g = _graph()
    try:
        gate = g.gates.load(gate_id)
        if not gate:
            console.print(f"[red]Гейт {gate_id} не найден.[/red]")
            raise typer.Exit(1)
        gate = g.gates.decide(gate_id, approved=approved, decided_by="cli-owner", comment=comment)
        console.print(f"[green]Гейт {gate_id} -> {gate.status.value}[/green]")
    finally:
        g.close()


# ------------------------------------------------------------------ demo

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
    reload: bool = typer.Option(False, "--reload", help="Автоперезагрузка при изменении кода (dev)"),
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
    d = Deployer(
        workdir_root=s.workdir_root,
        netlify_token=s.netlify_token,
        vercel_token=s.vercel_token,
    )
    res = d.deploy(project_id)
    console.print(f"[bold]{'OK' if res.ok else 'FAIL'}[/bold] platform={res.platform} dry={res.dry_run}")
    console.print(f"URL: [cyan]{res.url}[/cyan]")
    if res.log:
        console.print(f"Log: {res.log[-300:]}")
    if res.manifest_path:
        console.print(f"Manifest: {res.manifest_path}")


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
                console.print("[green]Нет открытых гейтов. Поток завершён или ждёт новых событий.[/green]")
                break
            for gate in pending:
                console.print(
                    f"\n[yellow]⏳ Гейт: {gate.gate_id} ({gate.gate_type.value})\n{gate.description}[/yellow]"
                )
                choice = typer.prompt("approve / reject / skip", default="approve")
                if choice == "skip":
                    continue
                g.gates.decide(gate.gate_id, approved=(choice == "approve"), decided_by="console-owner")
                console.print("[green]Гейт решён. Продолжаю граф...[/green]")
                state = g.run(thread_id)
                _print_state(state)
    finally:
        g.close()


# ------------------------------------------------------------------ helpers

def _print_state(state: dict) -> None:
    phase = state.get("phase", "?")
    console.print(f"\n[bold cyan]Фаза: {phase}[/bold cyan]")
    ps = state.get("project_state")
    if ps:
        tasks = ps.get("tasks", {})
        done = sum(1 for r in tasks.values() if r.get("status") == "done")
        console.print(f"Прогресс: [green]{done}[/green]/{len(tasks)} задач done "
                      f"(pct={ps.get('overall_progress_pct')})")
        for tid, run in list(tasks.items())[:5]:
            console.print(f"  {tid}: {run.get('status')} {run.get('test_result', '')} {run.get('notes', '')[:40]}")
    if state.get("plan_escalated"):
        console.print(f"[red]Планирование эскалировано: {state['plan_escalated']}[/red]")
    if state.get("errors"):
        console.print(f"[red]Ошибки: {state['errors'][-3:]}[/red]")
    if state.get("latest_report"):
        console.print(f"[dim]{state['latest_report']}[/dim]")


def _print_gates(g: FactoryGraph) -> None:
    pending = g.gates.list_gates()
    if pending:
        console.print("\n[bold]Открытые гейты:[/bold]")
        for gate in pending:
            if gate.status.value == "pending":
                console.print(f"  • {gate.gate_id} ({gate.gate_type.value}): {gate.description[:70]}")


if __name__ == "__main__":
    app()
