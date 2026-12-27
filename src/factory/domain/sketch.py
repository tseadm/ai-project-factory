"""Набросок продукта за секунды (L96): суть и выгоды человеческим языком.

Первый пиксель (L86) закрыл пустоту: пока идёт забег, по адресу превью видно
хоть что-то. Но там были **слова владельца** и лестница шагов — человек читал
свою же фразу и не получал ответа «что я с этого получу».

Набросок отвечает на три вопроса за миллисекунды:

* **что это** — `title`, `kind`, `one_liner`, `essence`;
* **кому** — `audience`;
* **какая выгода** — `benefits` (короткий заголовок + объяснение);
* **как это работает** — `how` (три шага);
* **с чего начать** — `cta`.

Поля `source` и `note` — про честность: черновик детерминированный
(`source="draft"`), модель может его уточнить (`source="llm"`), а если она не
успела — в `note` написано, почему на странице остался черновик.
"""

from __future__ import annotations

from pydantic import Field

from factory.domain import FactoryModel

#: Сколько выгод показывать человеку. Первый экран — не простыня.
MAX_BENEFITS = 4

#: Длина одного пункта «как это работает».
HOW_LIMIT = 160


class Benefit(FactoryModel):
    """Одна выгода для человека: заголовок и объяснение, почему это важно."""

    title: str = Field(default="", max_length=80)
    detail: str = Field(default="", max_length=240)


class Sketch(FactoryModel):
    """Набросок проекта: суть, выгоды, как работает и с чего начать."""

    idea: str = Field(default="", max_length=600)
    title: str = Field(default="", max_length=120)
    kind: str = Field(default="landing", max_length=16)
    one_liner: str = Field(default="", max_length=200)
    essence: str = Field(default="", max_length=600)
    audience: str = Field(default="", max_length=160)
    benefits: list[Benefit] = Field(default_factory=list)
    how: list[str] = Field(default_factory=list)
    cta: str = Field(default="", max_length=120)
    accent: str = Field(default="#4c7dff", max_length=16)
    #: `draft` — детерминированный черновик, `llm` — уточнено моделью.
    source: str = Field(default="draft", max_length=16)
    #: Сколько миллисекунд занял набросок (замер честный, а не «мгновенно»).
    elapsed_ms: int = 0
    #: Почему набросок такой: таймаут модели, её ошибка или пустая идея.
    note: str = Field(default="", max_length=240)

    def as_dict(self) -> dict[str, object]:
        """Плоский словарь для API и логов."""
        return {
            "idea": self.idea,
            "title": self.title,
            "kind": self.kind,
            "one_liner": self.one_liner,
            "essence": self.essence,
            "audience": self.audience,
            "benefits": [
                {"title": item.title, "detail": item.detail} for item in self.benefits
            ],
            "how": list(self.how),
            "cta": self.cta,
            "accent": self.accent,
            "source": self.source,
            "elapsed_ms": self.elapsed_ms,
            "note": self.note,
        }
