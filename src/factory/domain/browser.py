"""Браузерный визуальный цикл: скриншот → дифф → находка → фикс (L94).

До этого у фабрики были две отдельные проверки интерфейса, и обе не замыкали
цикл:

  * `external_checks.PLAYWRIGHT_PAGE` открывал стартовую страницу и говорил
    «белый экран / `TypeError` в консоли», но ничего не сравнивал и не оставлял
    следа, по которому можно понять **где** сломалось;
  * `design_contract` (DCE) судил макет внешним бинарём `dce` — это отдельный
    инструмент, которого в системе может не быть вовсе, и он смотрит на спеку
    макета, а не на то, что реально увидел человек.

Здесь лежит третий, свой: **скриншот реальной страницы** (десктоп и телефон),
**попиксельный дифф** с замороженным эталоном, и находки с адресом (где именно
разошлось), которые уходят в отчёт верификатора и превращаются в задачи-фиксы
`services.autofix` — то есть замыкаются в тот же цикл execution → verification,
что и остальные дефекты.

Никаких вердиктов от LLM: `pass` — измерение совпало, `fail` — есть блокирующая
находка, `error` — измерение не состоялось, `skipped` — прогона не было (нет
браузера, нет страницы, выключено флагом). `skipped` и `error` — это НЕ зелёный.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import Field

from . import FactoryModel

BROWSER_VERDICTS = ("pass", "fail", "error", "skipped")
# Область находки: интерфейс (`design`) или поведение (`functional`).
BROWSER_AREAS = ("functional", "design", "spec")


class BrowserIssue(FactoryModel):
    """Одно наблюдение браузера, готовое стать находкой верификатора."""

    area: str = Field(default="design", pattern=r"^(functional|design|spec)$")
    severity: str = Field(default="error", pattern=r"^(info|warning|error|critical)$")
    title: str = Field(min_length=1, max_length=200)
    detail: str = Field(default="", max_length=2000)
    # Экран, на котором нашли (`desktop`/`mobile`) — чтобы фикс знал ширину.
    viewport: str = Field(default="", max_length=20)
    # Файл-подсказка: по нему `autofix.spec_for_finding` строит исполняемую проверку.
    file: str = Field(default="", max_length=200)


class ShotDiff(FactoryModel):
    """Результат сравнения скриншота с эталоном по одному экрану."""

    viewport: str = Field(min_length=1, max_length=20)
    width: int = Field(default=0, ge=0)
    height: int = Field(default=0, ge=0)
    changed_pixels: int = Field(default=0, ge=0)
    total_pixels: int = Field(default=0, ge=0)
    ratio: float = Field(default=0.0, ge=0.0, le=100.0)
    # Прямоугольник изменений `[x0, y0, x1, y1]` — адрес дефекта, а не «что-то не так».
    bbox: tuple[int, int, int, int] | None = None
    # Словесный адрес: «верх слева», «низ по центру» — его читает исполнитель.
    band: str = Field(default="", max_length=60)
    shot: str = Field(default="", max_length=400)
    baseline: str = Field(default="", max_length=400)
    diff_image: str = Field(default="", max_length=400)
    # Эталон снят в этом прогоне: сравнивать было не с чем.
    baseline_created: bool = False
    # Размер кадра изменился — тогда дифф считается «весь экран».
    resized: bool = False
    note: str = Field(default="", max_length=500)


class BrowserReport(FactoryModel):
    """Итог браузерного прогона проекта: скриншоты, диффы, находки."""

    report_id: str = Field(default_factory=lambda: f"browser-{uuid.uuid4().hex[:8]}")
    project_id: str = ""
    verdict: str = Field(default="skipped", pattern=r"^(pass|fail|error|skipped)$")
    # Страница, которую открывали (относительный путь в проекте).
    page: str = ""
    url: str = ""
    viewports: list[str] = Field(default_factory=list)
    diffs: list[ShotDiff] = Field(default_factory=list)
    issues: list[BrowserIssue] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    page_errors: list[str] = Field(default_factory=list)
    failed_requests: list[str] = Field(default_factory=list)
    # Экраны с горизонтальной прокруткой: `[(viewport, overflow_px)]` как текст.
    overflows: list[str] = Field(default_factory=list)
    text_len: int = Field(default=0, ge=0)
    notes: list[str] = Field(default_factory=list)
    reason: str = Field(default="", max_length=2000)
    duration_ms: int = Field(default=0, ge=0)
    ran_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    # ------------------------------------------------------------------

    def has_verdict(self) -> bool:
        """Был ли прогон: `skipped` и `error` вердикта об интерфейсе не дают."""
        return self.verdict in ("pass", "fail")

    def blocking(self) -> list[BrowserIssue]:
        return [i for i in self.issues if i.severity in ("error", "critical")]

    def worst_diff(self) -> ShotDiff | None:
        """Самый большой дифф — для сводки одной строкой."""
        if not self.diffs:
            return None
        return max(self.diffs, key=lambda d: d.ratio)

    def summary_line(self) -> str:
        if self.verdict == "skipped":
            return f"браузерный прогон пропущен: {self.reason or 'нет браузера'}"
        if self.verdict == "error":
            return f"браузерный прогон не состоялся: {self.reason or 'измерение не снято'}"
        worst = self.worst_diff()
        diff_part = (
            f", худший дифф {worst.ratio:.1f}% ({worst.viewport})" if worst else ""
        )
        return (
            f"экранов {len(self.viewports)}, находок {len(self.issues)}"
            f" (блокирующих {len(self.blocking())}){diff_part}"
        )
