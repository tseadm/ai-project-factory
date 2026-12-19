"""Дизайн-артефакты (этап DESIGN, раздел 3.2).

Дизайн-агент создаёт макет (Figma-совместимый JSON + HTML-превью) ДО
планирования. Планировщик обязан ссылаться на design tokens, а исполнитель
сверяет результат с макетом (design conformance).

Figma API требует платного/приватного токена, поэтому по умолчанию работает
локальный «Figma-совместимый» документ: структура узлов повторяет Figma REST
(frames/nodes/styles), его можно импортировать в Figma через плагин или
отправить в реальный API при наличии токена.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import Field, field_validator

from . import FactoryModel

DESIGN_STATUSES = ("draft", "approved", "rejected", "implemented")


class DesignToken(FactoryModel):
    """Токен дизайн-системы (цвет/шрифт/отступ/радиус)."""

    name: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=120)
    kind: str = Field(default="color", pattern=r"^(color|font|spacing|radius|shadow|size)$")


class DesignNode(FactoryModel):
    """Узел макета (аналог Figma node: FRAME/TEXT/RECTANGLE/COMPONENT)."""

    node_id: str = Field(default_factory=lambda: f"n{uuid.uuid4().hex[:8]}")
    name: str = Field(min_length=1, max_length=120)
    type: str = Field(
        default="FRAME",
        pattern=r"^(FRAME|GROUP|TEXT|RECTANGLE|ELLIPSE|COMPONENT|INSTANCE)$",
    )
    # Геометрия в CSS-пикселях (Figma absoluteBoundingBox)
    x: float = 0.0
    y: float = 0.0
    width: float = Field(default=0.0, ge=0.0)
    height: float = Field(default=0.0, ge=0.0)
    text: str = ""
    fill: str = ""          # ссылка на токен или hex
    font_size: float = 0.0
    children: list[DesignNode] = Field(default_factory=list)


class DesignSpec(FactoryModel):
    """Полный макет проекта: экраны, токены, компоненты, критерии соответствия."""

    design_id: str = Field(default_factory=lambda: f"design-{uuid.uuid4().hex[:8]}")
    project_id: str = ""
    title: str = Field(min_length=1, max_length=200)
    style_guide: str = Field(default="", max_length=4000, description="Словесное описание стиля")
    tokens: list[DesignToken] = Field(default_factory=list)
    screens: list[DesignNode] = Field(default_factory=list)
    components: list[str] = Field(
        default_factory=list,
        description="Имена переиспользуемых компонентов",
    )
    conformance_criteria: list[str] = Field(
        default_factory=list,
        description="Машинно-проверяемые критерии соответствия реализации макету",
    )
    status: str = Field(default="draft", pattern=r"^(draft|approved|rejected|implemented)$")
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    figma_file_key: str = ""   # заполняется при реальной отправке в Figma API
    preview_path: str = ""     # путь к сгенерированному HTML-превью

    @field_validator("screens")
    @classmethod
    def _require_screens(cls, v: list[DesignNode]) -> list[DesignNode]:
        if not v:
            raise ValueError("Макет должен содержать хотя бы один экран")
        return v

    def token_map(self) -> dict[str, str]:
        return {t.name: t.value for t in self.tokens}

    def to_figma_document(self) -> dict:
        """Figma-совместимый документ (структура близка к REST /v1/files)."""

        def node_dict(n: DesignNode) -> dict:
            return {
                "id": n.node_id,
                "name": n.name,
                "type": n.type,
                "absoluteBoundingBox": {"x": n.x, "y": n.y, "width": n.width, "height": n.height},
                "characters": n.text,
                "fills": [{"type": "SOLID", "color": n.fill}] if n.fill else [],
                "style": {"fontSize": n.font_size} if n.font_size else {},
                "children": [node_dict(c) for c in n.children],
            }

        return {
            "name": self.title,
            "document": {
                "id": self.design_id,
                "type": "DOCUMENT",
                "children": [node_dict(s) for s in self.screens],
            },
            "styles": {t.name: {"type": t.kind, "value": t.value} for t in self.tokens},
            "components": self.components,
        }
