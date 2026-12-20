"""Экономика потока: сколько денег стоил LLM (USD) — юнит-экономика продукта.

`llm_usage.json` — дневной счётчик провайдеров: отвечает на вопрос «сколько
потрачено сегодня», но не на вопрос «сколько стоил вот этот продукт»: файл
перезаписывается каждый день и ничего не знает про потоки. Поэтому расход
дополнительно накапливается в `llm_spend.json` по проектам — это и есть
юнит-экономика: расход на поток против его выручки (MRR).

Файлы живут рядом с `data/` фабрики (`<workdir_root>/..`), пишутся атомарно
(tmp + replace) и терпимы к битому содержимому: испорченный файл — это
потерянная статистика, а не сломанный прогон.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("factory.economics")

DAILY_USAGE_FILE = "llm_usage.json"
SPEND_FILE = "llm_spend.json"


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


@dataclass
class ProjectSpend:
    """Сколько денег стоил LLM для одного потока (накопительно за всё время)."""

    project_id: str
    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens: int = 0
    est_cost_usd: float = 0.0
    # Вызовы, для которых цена модели неизвестна: деньги — оценка СНИЗУ.
    unpriced_requests: int = 0
    first_date: str = ""
    last_date: str = ""
    by_provider: dict = field(default_factory=dict)

    @property
    def cost_known(self) -> bool:
        return self.unpriced_requests == 0

    def as_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "requests": self.requests,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tokens": self.tokens,
            "est_cost_usd": round(self.est_cost_usd, 6),
            "unpriced_requests": self.unpriced_requests,
            "cost_known": self.cost_known,
            "first_date": self.first_date,
            "last_date": self.last_date,
            "by_provider": self.by_provider,
        }

    @classmethod
    def from_dict(cls, project_id: str, raw: dict) -> ProjectSpend:
        return cls(
            project_id=project_id,
            requests=int(raw.get("requests") or 0),
            prompt_tokens=int(raw.get("prompt_tokens") or 0),
            completion_tokens=int(raw.get("completion_tokens") or 0),
            tokens=int(raw.get("tokens") or 0),
            est_cost_usd=float(raw.get("est_cost_usd") or 0.0),
            unpriced_requests=int(raw.get("unpriced_requests") or 0),
            first_date=str(raw.get("first_date") or ""),
            last_date=str(raw.get("last_date") or ""),
            by_provider=dict(raw.get("by_provider") or {}),
        )


class SpendLedger:
    """Накопитель расхода по потокам (`llm_spend.json`)."""

    def __init__(self, root: Path | str):
        self.root = Path(root)

    @property
    def path(self) -> Path:
        return self.root / SPEND_FILE

    def _load(self) -> dict[str, ProjectSpend]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("%s не прочитан (%s) — статистика начнётся заново", self.path, exc)
            return {}
        projects = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(projects, dict):
            return {}
        out: dict[str, ProjectSpend] = {}
        for pid, raw in projects.items():
            if isinstance(raw, dict):
                out[str(pid)] = ProjectSpend.from_dict(str(pid), raw)
        return out

    def _save(self, projects: dict[str, ProjectSpend]) -> None:
        payload = {
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "projects": {pid: spend.as_dict() for pid, spend in projects.items()},
        }
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning("Не удалось сохранить %s: %s", self.path, exc)

    def add(
        self,
        project_id: str,
        *,
        provider: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
        priced: bool = True,
        day: str = "",
    ) -> ProjectSpend:
        """Добавить один вызов LLM в копилку потока."""
        projects = self._load()
        spend = projects.get(project_id) or ProjectSpend(project_id=project_id)
        day = day or _today()
        spend.requests += 1
        spend.prompt_tokens += max(int(prompt_tokens), 0)
        spend.completion_tokens += max(int(completion_tokens), 0)
        spend.tokens += max(int(prompt_tokens), 0) + max(int(completion_tokens), 0)
        spend.est_cost_usd = round(spend.est_cost_usd + max(float(cost_usd), 0.0), 6)
        if not priced:
            spend.unpriced_requests += 1
        spend.first_date = spend.first_date or day
        spend.last_date = day
        prov = spend.by_provider.setdefault(
            provider, {"requests": 0, "tokens": 0, "est_cost_usd": 0.0}
        )
        prov["requests"] = int(prov.get("requests") or 0) + 1
        prov["tokens"] = int(prov.get("tokens") or 0) + max(int(prompt_tokens), 0) + max(
            int(completion_tokens), 0
        )
        prov["est_cost_usd"] = round(float(prov.get("est_cost_usd") or 0.0) + cost_usd, 6)
        projects[project_id] = spend
        self._save(projects)
        return spend

    def for_project(self, project_id: str) -> ProjectSpend | None:
        return self._load().get(project_id)

    def all(self) -> list[ProjectSpend]:
        return sorted(self._load().values(), key=lambda s: s.est_cost_usd, reverse=True)


def read_daily_usage(root: Path | str) -> dict:
    """Дневной `llm_usage.json` как есть (пустой dict, если файла нет или он битый)."""
    path = Path(root) / DAILY_USAGE_FILE
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def requests_word(count: int) -> str:
    """Русское склонение: 1 запрос, 2 запроса, 5 запросов."""
    n = abs(int(count))
    if n % 10 == 1 and n % 100 != 11:
        return "запрос"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "запроса"
    return "запросов"


def spend_line(spend: ProjectSpend, mrr_usd: float = 0.0) -> str:
    """Строка отчёта про деньги: расход на LLM и окупаемость против MRR."""
    tokens = f"{spend.tokens:,}".replace(",", " ")
    line = (
        f"**Расход на LLM:** ${spend.est_cost_usd:.4f} "
        f"за {spend.requests} {requests_word(spend.requests)} ({tokens} токенов)"
    )
    if not spend.cost_known:
        line += (
            f" — {spend.unpriced_requests} вызовов без известной цены: "
            "сумма — оценка снизу (задайте FACTORY_<PROVIDER>__COST_PER_1M_*_USD)"
        )
    if mrr_usd > 0:
        payback = "окупился" if mrr_usd >= spend.est_cost_usd else "пока нет"
        line += f"; MRR ${mrr_usd:.2f} → расход {payback}"
    return line
