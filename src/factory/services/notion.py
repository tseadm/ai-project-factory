"""Сервисный агент синхронизации с Notion (раздел 3.3).

Не LLM — обычный скрипт с Notion API: записывает граф задач как связанные
записи Project -> Tasks (Status, Assigned Model, Test Result).

В mock/оффлайн-режиме (нет ключа) пишет JSON-снапшот в data/, чтобы
локальная разработка и тесты не зависели от сети.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx

from factory.domain.task import TaskGraph

logger = logging.getLogger("factory.notion")


class NotionClient:
    def __init__(
        self,
        api_key: str = "",
        ideas_db: str = "",
        projects_db: str = "",
        tasks_db: str = "",
        snapshot_dir: Path | None = None,
    ):
        self.api_key = api_key
        self.ideas_db = ideas_db
        self.projects_db = projects_db
        self.tasks_db = tasks_db
        self.snapshot_dir = snapshot_dir or Path("data/notion_snapshots")

    @property
    def enabled(self) -> bool:
        return bool(self.api_key and self.projects_db and self.tasks_db)

    # ------------------------------------------------------------------

    def sync_task_graph(self, graph: TaskGraph) -> str:
        """Записать граф задач: Project-запись + дочерние Task-записи.

        Возвращает project page id (или снапшот-файл в mock-режиме).
        """
        if self.enabled:
            return self._sync_real(graph)
        return self._sync_snapshot(graph)

    def sync_ideas(self, ideas: list[dict], project_id: str = "pipeline") -> None:
        """Записать шорт-лист идей в базу Notion (или снапшот в mock-режиме).

        Идеи пишутся до одобрения владельцем — это просто аудит-след,
        не публикация.
        """
        if not self.enabled or not self.ideas_db:
            self._snapshot_ideas(ideas, project_id)
            return
        headers = self._headers()
        with httpx.Client(timeout=30.0, headers=headers) as client:
            for idea in ideas[:5]:
                title = (idea.get("title") or "Без названия")[:200]
                client.post(
                    "https://api.notion.com/v1/pages",
                    json={
                        "parent": {"database_id": self.ideas_db},
                        "properties": {
                            "Name": {"title": [{"text": {"content": title}}]},
                            "Status": {"select": {"name": "shortlisted"}},
                        },
                    },
                )

    def update_task_statuses(
        self,
        graph: TaskGraph,
        statuses: dict[str, str],
        project_id: str = "",
    ) -> None:
        """Обновить статусы задач в Notion после исполнения/QA.

        statuses: task_id -> "done" | "failed" | ...
        В mock-режиме — обновляет снапшот (если он был записан).

        ВАЖНО: раньше здесь создавались НОВЫЕ страницы задач (POST /v1/pages),
        из-за чего в базе появлялись дубли при каждом прогоне. Теперь ищем
        существующую страницу по заголовку и делаем PATCH /v1/pages/{id}.
        """
        if not self.enabled:
            return
        headers = self._headers()
        with httpx.Client(timeout=30.0, headers=headers) as client:
            existing = self._find_task_pages(client, graph)
            for tid, status in statuses.items():
                page_id = existing.get(tid)
                if not page_id:
                    logger.warning("Notion: страница задачи %s не найдена — пропуск", tid)
                    continue
                r = client.patch(
                    f"https://api.notion.com/v1/pages/{page_id}",
                    json={"properties": {"Status": {"select": {"name": status}}}},
                )
                if r.status_code >= 400:
                    logger.warning("Notion update %s failed: %s", tid, r.text[:200])

    def _find_task_pages(self, client: httpx.Client, graph: TaskGraph) -> dict[str, str]:
        """task_id -> page_id для задач проекта.

        Обходит пагинацию Notion (`has_more`/`next_cursor`): без этого проект
        с >100 задач терял бы часть страниц и статусы не обновлялись.
        """
        wanted = {t.task_id for t in graph.tasks}
        found: dict[str, str] = {}
        cursor: str | None = None

        for _ in range(50):  # предохранитель: 50 * 100 = 5000 страниц
            body: dict = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            try:
                r = client.post(
                    f"https://api.notion.com/v1/databases/{self.tasks_db}/query",
                    json=body,
                )
            except httpx.HTTPError as exc:
                logger.warning("Notion query tasks failed: %s", exc)
                return found
            if r.status_code >= 400:
                logger.warning("Notion query tasks failed: %s %s", r.status_code, r.text[:200])
                return found

            payload = r.json()
            for page in payload.get("results", []):
                title_parts = page.get("properties", {}).get("Name", {}).get("title", [])
                title = "".join(p.get("plain_text", "") for p in title_parts)
                tid = title.split(":", 1)[0].strip()
                if tid in wanted and tid not in found:
                    found[tid] = page["id"]

            if not payload.get("has_more"):
                break
            cursor = payload.get("next_cursor")
            if not cursor:
                break

        return found

    # ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }

    def _snapshot_ideas(self, ideas: list[dict], project_id: str) -> None:
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        out = self.snapshot_dir / f"ideas_{project_id[:8]}.json"
        out.write_text(json.dumps(ideas, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info("[Notion dry] идеи: %s", out)

    # ------------------------------------------------------------------ real

    def _sync_real(self, graph: TaskGraph) -> str:
        """Создать/переиспользовать Project-страницу и синхронизировать задачи.

        Идемпотентность: при resume граф может пройти planning повторно.
        Ищем существующую Project-страницу по имени и обновляем её, а не
        плодим дубли. Задачи — upsert по task_id (PATCH существующих).
        """
        headers = self._headers()
        project_name = f"Project {graph.project_id[:8]}"
        with httpx.Client(timeout=30.0, headers=headers) as client:
            project_page = self._upsert_project_page(client, project_name, graph.plan_status)
            existing_tasks = self._find_task_pages(client, graph)

            for t in graph.tasks:
                props = {
                    "Name": {"title": [{"text": {"content": f"{t.task_id}: {t.title}"}}]},
                    "Project": {"relation": [{"id": project_page}]},
                    "Status": {"select": {"name": t.status}},
                    "Assigned Model": {"select": {"name": t.assigned_model or "—"}},
                    "Test Result": {"select": {"name": t.test_result or "—"}},
                }
                page_id = existing_tasks.get(t.task_id)
                if page_id:
                    client.patch(
                        f"https://api.notion.com/v1/pages/{page_id}",
                        json={"properties": props},
                    )
                else:
                    client.post(
                        "https://api.notion.com/v1/pages",
                        json={"parent": {"database_id": self.tasks_db}, "properties": props},
                    )
        return project_page

    def _upsert_project_page(self, client: httpx.Client, name: str, status: str) -> str:
        """Найти Project-страницу по имени или создать. Возвращает page_id."""
        r = client.post(
            f"https://api.notion.com/v1/databases/{self.projects_db}/query",
            json={
                "filter": {"property": "Name", "title": {"equals": name}},
                "page_size": 1,
            },
        )
        if r.status_code < 400:
            results = r.json().get("results", [])
            if results:
                page_id = results[0]["id"]
                client.patch(
                    f"https://api.notion.com/v1/pages/{page_id}",
                    json={"properties": {"Status": {"select": {"name": status}}}},
                )
                return page_id

        r = client.post(
            "https://api.notion.com/v1/pages",
            json={
                "parent": {"database_id": self.projects_db},
                "properties": {
                    "Name": {"title": [{"text": {"content": name}}]},
                    "Status": {"select": {"name": status}},
                },
            },
        )
        if r.status_code >= 400:
            raise RuntimeError(f"Notion create project failed: {r.status_code} {r.text[:300]}")
        return r.json()["id"]

    # ------------------------------------------------------------------ snapshot

    def _sync_snapshot(self, graph: TaskGraph) -> str:
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        out = self.snapshot_dir / f"project_{graph.project_id[:8]}.json"
        out.write_text(
            json.dumps(graph.model_dump(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("[Notion dry] снапшот плана: %s", out)
        return str(out)
