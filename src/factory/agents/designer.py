"""Design Agent (раздел 3.2): макет до начала разработки.

Порядок:
1. LLM генерирует DesignSpec (строгий JSON): токены, экраны, компоненты,
   критерии соответствия.
2. Макет сохраняется как Figma-совместимый JSON + HTML-превью в workdir.
3. При наличии FIGMA_TOKEN документ отправляется в Figma API (иначе локально).

Планировщик получает design tokens и обязан ссылаться на них в задачах,
исполнитель сверяет результат с макетом (см. agents/verifier.py).
"""

from __future__ import annotations

import html
import json
import logging
from pathlib import Path

from factory.agents.base import Agent
from factory.domain.design import DesignNode, DesignSpec, DesignToken
from factory.domain.idea import Idea
from factory.llm import LLMClient

logger = logging.getLogger("factory.agents.designer")


class DesignAgent(Agent):
    """Создаёт дизайн-макет проекта (Figma-совместимый документ + превью)."""

    name = "designer"

    def __init__(self, llm: LLMClient, workdir: str | Path, figma_token: str = ""):
        super().__init__(llm)
        self.workdir = Path(workdir)
        self.figma_token = figma_token

    # ------------------------------------------------------------------

    def design(self, idea: Idea) -> DesignSpec:
        """Сгенерировать макет по идее. Возвращает валидированный DesignSpec."""
        prompt = (
            f"Ты — продуктовый дизайнер. Идея: {idea.title}\n"
            f"Описание: {idea.description}\nЦелевой рынок: {idea.target_market}\n"
            "Создай макет (JSON DesignSpec):\n"
            " - tokens: цвета/шрифты/отступы/радиусы (name+value+kind);\n"
            " - screens: минимум 1 экран (FRAME) с дочерними узлами (TEXT/RECTANGLE/COMPONENT);\n"
            " - components: переиспользуемые компоненты;\n"
            " - conformance_criteria: машинно-проверяемые критерии (например 'наличие <form>', "
            "'цвет primary = #2563EB', 'заголовок h1 присутствует');\n"
            " - style_guide: краткое словесное описание стиля.\n"
            "Геометрия в CSS-пикселях. Только валидный JSON по схеме."
        )
        spec = self.llm.complete_json(prompt, schema=DesignSpec, temperature=0.4)
        spec.project_id = idea.idea_id
        self.log("макет создан: %d экранов, %d токенов", len(spec.screens), len(spec.tokens))
        return spec

    # ------------------------------------------------------------------

    def persist(self, spec: DesignSpec) -> DesignSpec:
        """Сохранить макет: design.json, figma.json, preview.html."""
        self.workdir.mkdir(parents=True, exist_ok=True)
        (self.workdir / "design.json").write_text(
            spec.model_dump_json(indent=2), encoding="utf-8"
        )
        (self.workdir / "figma.json").write_text(
            json.dumps(spec.to_figma_document(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        preview = self.workdir / "design-preview.html"
        preview.write_text(self._render_preview(spec), encoding="utf-8")
        spec.preview_path = str(preview)
        if self.figma_token:
            spec.figma_file_key = self._push_to_figma(spec)
        return spec

    # ------------------------------------------------------------------

    def _render_preview(self, spec: DesignSpec) -> str:
        """HTML-превью макета (без внешних зависимостей)."""
        tokens = spec.token_map()
        blocks: list[str] = []
        for screen in spec.screens:
            blocks.append(self._render_node(screen, tokens, depth=0))
        token_rows = "".join(
            f"<li><code>{html.escape(t.name)}</code>: {html.escape(t.value)} "
            f"<em>({html.escape(t.kind)})</em></li>"
            for t in spec.tokens
        )
        return (
            "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(spec.title)} — макет</title>"
            "<style>body{font-family:system-ui,sans-serif;margin:24px;background:#0f172a;color:#e2e8f0}"
            ".screen{border:1px dashed #475569;padding:16px;margin:16px 0;border-radius:8px}"
            ".node{margin:6px 0;padding:6px;border-left:2px solid #334155}"
            "h1,h2,h3{margin:8px 0}code{color:#7dd3fc}</style></head><body>"
            f"<h1>{html.escape(spec.title)}</h1>"
            f"<p>{html.escape(spec.style_guide)}</p>"
            f"<h2>Токены</h2><ul>{token_rows}</ul>"
            f"<h2>Экраны</h2>{''.join(blocks)}"
            "</body></html>"
        )

    def _render_node(self, node: DesignNode, tokens: dict[str, str], depth: int) -> str:
        fill = tokens.get(node.fill, node.fill)
        style = f"color:{fill};" if fill and node.type == "TEXT" else ""
        if node.type == "TEXT":
            tag = "h2" if node.font_size >= 24 else "p"
            body = f"<{tag} style=\"{style}\">{html.escape(node.text)}</{tag}>"
        elif node.type in ("FRAME", "GROUP"):
            body = f"<div class=\"screen\"><strong>{html.escape(node.name)}</strong>"
            body += "".join(self._render_node(c, tokens, depth + 1) for c in node.children)
            body += "</div>"
        else:
            body = f"<div class=\"node\">{html.escape(node.name)}</div>"
        return body

    # ------------------------------------------------------------------

    def _push_to_figma(self, spec: DesignSpec) -> str:
        """Отправка в Figma API. Ошибка не роняет пайплайн — макет уже локально."""
        try:
            import httpx

            resp = httpx.post(
                "https://api.figma.com/v1/files",
                headers={"X-Figma-Token": self.figma_token},
                json=spec.to_figma_document(),
                timeout=30.0,
            )
            if resp.status_code < 300:
                return str(resp.json().get("key", ""))
            logger.warning("Figma API вернул %s: %.200s", resp.status_code, resp.text)
        except Exception as exc:  # noqa: BLE001 — Figma вторична
            logger.warning("Не удалось отправить макет в Figma: %s", exc)
        return ""


def default_tokens() -> list[DesignToken]:
    """Базовые токены, если LLM не дал ни одного (fail-safe для mock/демо)."""
    return [
        DesignToken(name="primary", value="#2563EB", kind="color"),
        DesignToken(name="surface", value="#0F172A", kind="color"),
        DesignToken(name="font-base", value="system-ui", kind="font"),
        DesignToken(name="radius-md", value="8px", kind="radius"),
    ]
