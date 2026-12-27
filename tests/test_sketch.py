"""L96: набросок за секунды — суть проекта и выгоды человеческими словами.

Проверяем три обещания и одну границу:

* черновик **отвечает сразу** — детерминированно, без сети и без модели;
* ответ **по делу**: суть, кому, три выгоды, как это работает, призыв к
  действию — и ни одной выдуманной цифры;
* модель **может уточнить**, но не может задержать ответ: таймаут, ошибка и
  пустой ответ модели оставляют черновик с честной причиной в `note`;
* граница: набросок — обещание (`first_paint`), он живёт в черновике превью и
  никогда не попадает в каталог продукта.
"""

from __future__ import annotations

import html
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from factory.domain.sketch import MAX_BENEFITS
from factory.services import first_paint as fp
from factory.services import product_kind as pk
from factory.services import sketch as sk

IDEA = "Страница записи для барбершопа: три мастера, услуги и цены, клиент бронирует сам"
SHOP = "Магазин: каталог товаров, корзина и доставка по городу"
APP = (
    "Веб-приложение с личным кабинетом: вход по почте, база данных клиентов, "
    "аналитика и уведомления, поиск и фильтры по заявкам"
)
CN = "记账应用。三个页面和导出"


# ---------------------------------------------------------------------------
# Черновик: ответ за миллисекунды
# ---------------------------------------------------------------------------

class TestDraftSketch:
    def test_the_sketch_answers_without_any_model(self):
        result = sk.draft_sketch(IDEA)
        assert result.source == "draft"
        assert result.note == ""

    def test_the_answer_is_fast(self):
        result = sk.draft_sketch(IDEA)
        assert result.elapsed_ms < 200
        assert sk.LLM_TIMEOUT_SECONDS <= 10

    def test_the_same_idea_gives_the_same_sketch(self):
        first = sk.draft_sketch(IDEA).as_dict()
        second = sk.draft_sketch(IDEA).as_dict()
        first.pop("elapsed_ms")
        second.pop("elapsed_ms")
        assert first == second

    def test_the_sketch_names_the_point_who_and_what_you_get(self):
        result = sk.draft_sketch(IDEA)
        assert result.title
        assert result.essence.startswith("Что это:")
        assert result.audience
        assert result.cta
        assert 1 <= len(result.benefits) <= MAX_BENEFITS
        assert all(item.title and item.detail for item in result.benefits)

    def test_the_sketch_speaks_about_booking_not_about_shopping(self):
        result = sk.draft_sketch(IDEA)
        assert result.audience == "клиенты и мастера"
        assert result.cta == "Записаться"
        assert any("Запись без звонков" == item.title for item in result.benefits)

    def test_a_shop_idea_picks_the_shop_niche(self):
        result = sk.draft_sketch(SHOP)
        assert result.audience == "покупатели"
        assert any("заказ" in item.title.lower() for item in result.benefits)

    def test_the_sketch_has_three_steps_of_how_it_works(self):
        result = sk.draft_sketch(IDEA)
        assert len(result.how) == 3
        assert all(step.strip() for step in result.how)

    def test_an_empty_idea_is_still_answered(self):
        result = sk.draft_sketch("   \n ")
        assert result.title == fp.DEFAULT_TITLE
        assert result.audience
        assert result.benefits

    def test_a_long_idea_is_clipped(self):
        result = sk.draft_sketch("слово " * 400)
        assert len(result.idea) <= sk.IDEA_LIMIT + 1
        assert len(result.one_liner) <= sk.ONE_LINER_LIMIT + 1

    def test_a_chinese_idea_keeps_its_words(self):
        result = sk.draft_sketch(CN)
        assert result.title == "记账应用"
        assert result.audience == "те, кто ведёт деньги"

    def test_the_accent_is_chosen_by_the_idea(self):
        first = sk.draft_sketch(IDEA)
        second = sk.draft_sketch(IDEA)
        other = sk.draft_sketch(SHOP)
        assert first.accent == second.accent
        assert first.accent in sk.ACCENTS
        assert other.accent in sk.ACCENTS

    def test_the_idea_is_not_rewritten(self):
        result = sk.draft_sketch(IDEA)
        assert result.idea == IDEA


# ---------------------------------------------------------------------------
# Ниша и тип продукта
# ---------------------------------------------------------------------------

class TestNiche:
    def test_the_niche_is_found_by_the_words_of_the_idea(self):
        assert sk.niche_of(IDEA).key == "booking"
        assert sk.niche_of(SHOP).key == "shop"
        assert sk.niche_of("Курс по истории: уроки, задания и проверка").key == "learning"

    def test_words_without_a_niche_fall_back_to_the_honest_general_one(self):
        niche = sk.niche_of("Что-то своё, ещё не придумал")
        assert niche.key == "general"
        assert niche.audience

    def test_the_type_matches_the_planner(self):
        assert sk.draft_sketch(APP).kind == pk.APP
        assert sk.draft_sketch(IDEA).kind == pk.LANDING
        assert pk.classify_text(APP).kind == pk.APP
        assert pk.classify_text("").kind == pk.LANDING

    def test_the_essence_names_the_type_in_plain_words(self):
        result = sk.draft_sketch(APP)
        assert "приложение" in result.essence


# ---------------------------------------------------------------------------
# Уточнение моделью: не может задержать ответ
# ---------------------------------------------------------------------------

class _FakeLLM:
    """Подставная модель: отвечает тем, что положили, или падает/спит."""

    def __init__(self, answer=None, *, error: Exception | None = None, delay: float = 0.0):
        self.answer = answer
        self.error = error
        self.delay = delay
        self.prompts: list[str] = []

    def complete_json(self, prompt, *, schema, provider=None, temperature=0.2,
                      max_retries=2):
        self.prompts.append(prompt)
        if self.delay:
            import time

            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.answer


def _answer(**kwargs) -> sk.LlmSketch:
    return sk.LlmSketch(**kwargs)


class TestEnrich:
    def test_a_model_sharpens_the_sketch(self):
        llm = _FakeLLM(_answer(
            one_liner="Запись клиентов сама, без звонков",
            essence="Клиент бронирует сам, а мастера видят свои окна.",
            audience="владельцы барбершопов",
            benefits=[
                {"title": "Ноль звонков", "detail": "Клиент выбирает время сам"},
                {"title": "Меньше неявок", "detail": "Напоминание приходит заранее"},
            ],
            how=["Клиент выбирает услугу", "Подтверждает время", "Мастер видит запись"],
            cta="Записаться",
        ))
        result = sk.sketch_of(IDEA, llm=llm)
        assert result.source == "llm"
        assert result.note == ""
        assert result.essence == "Клиент бронирует сам, а мастера видят свои окна."
        assert [item.title for item in result.benefits] == ["Ноль звонков", "Меньше неявок"]
        assert result.title == sk.draft_sketch(IDEA).title

    def test_the_prompt_asks_for_plain_words(self):
        llm = _FakeLLM(_answer(essence="Суть"))
        sk.sketch_of(IDEA, llm=llm)
        assert "не программист" in llm.prompts[0]
        assert "по-русски" in llm.prompts[0]

    def test_a_slow_model_does_not_hold_the_answer(self):
        llm = _FakeLLM(_answer(essence="Поздно"), delay=0.5)
        result = sk.sketch_of(IDEA, llm=llm, timeout_seconds=0.05)
        assert result.source == "draft"
        assert "не ответила" in result.note
        assert result.essence.startswith("Что это:")

    def test_a_broken_model_keeps_the_draft(self):
        llm = _FakeLLM(error=RuntimeError("ключ просрочен"))
        result = sk.sketch_of(IDEA, llm=llm)
        assert result.source == "draft"
        assert "RuntimeError" in result.note
        assert "ключ просрочен" not in result.note

    def test_an_empty_answer_is_not_called_enrichment(self):
        llm = _FakeLLM(_answer())
        result = sk.sketch_of(IDEA, llm=llm)
        assert result.source == "draft"
        assert "ничего нового" in result.note

    def test_a_partial_answer_keeps_the_draft_fields(self):
        llm = _FakeLLM(_answer(essence="Короткая суть от модели"))
        result = sk.sketch_of(IDEA, llm=llm)
        draft = sk.draft_sketch(IDEA)
        assert result.source == "llm"
        assert result.essence == "Короткая суть от модели"
        assert [item.title for item in result.benefits] == [
            item.title for item in draft.benefits
        ]
        assert result.how == draft.how

    def test_without_a_model_the_sketch_is_just_the_draft(self):
        result = sk.sketch_of(IDEA, llm=None)
        assert result.source == "draft"
        assert result.note == ""


# ---------------------------------------------------------------------------
# Страница черновика показывает набросок
# ---------------------------------------------------------------------------

class TestDraftPageShowsSketch:
    def test_the_page_shows_the_benefits_and_the_steps(self):
        page = fp.draft_html(IDEA, "qs-1")
        assert "Что вы получите" in page
        assert "Как это работает" in page
        assert "Запись без звонков" in page
        assert "Записаться" in page

    def test_the_page_is_honest_about_the_model(self):
        page = fp.draft_html(IDEA, "qs-1")
        assert "Набросок собран без модели" in page

    def test_a_sharpened_sketch_is_named_as_such(self):
        sketch = sk.draft_sketch(IDEA).model_copy(update={"source": "llm", "essence": "Суть"})
        page = fp.draft_html(IDEA, "qs-1", sketch=sketch)
        assert "Набросок уточнён моделью" in page
        assert "Суть" in page

    def test_the_page_escapes_the_sketch(self):
        sketch = sk.draft_sketch(IDEA).model_copy(update={"essence": "<script>alert(1)</script>"})
        raw = "<script>alert(1)</script>"
        page = fp.draft_html("<b>идея</b>", "qs-1", sketch=sketch)
        assert "<script>" not in page
        assert html.escape(raw) in page

    def test_a_junk_accent_does_not_break_the_page(self):
        sketch = {"essence": "Суть", "cta": "Начать", "accent": "red; background:url(x)"}
        page = fp.draft_html(IDEA, "qs-1", sketch=sketch)
        assert "background:url" not in page
        assert fp._DEFAULT_ACCENT in page

    def test_a_draft_page_stays_a_draft(self):
        page = fp.draft_html(IDEA, "qs-1")
        assert fp.is_draft(page) is True
        assert "Идея принята" in page


class TestSketchLivesInTheDraft:
    def test_write_draft_keeps_the_sketch_in_the_meta(self, tmp_path):
        root = tmp_path / "projects"
        fp.write_draft(root, "qs-1", IDEA)
        meta = fp.meta_path(root, "qs-1")
        assert meta is not None
        data = json.loads(meta.read_text(encoding="utf-8"))
        assert data["sketch"]["title"] == sk.draft_sketch(IDEA).title

    def test_set_sketch_redraws_the_page(self, tmp_path):
        root = tmp_path / "projects"
        fp.write_draft(root, "qs-2", IDEA)
        sharp = sk.draft_sketch(IDEA).model_copy(update={"source": "llm", "essence": "Новая суть"})
        assert fp.set_sketch(root, "qs-2", sharp) is not None
        page = fp.read_draft(root, "qs-2")
        assert "Новая суть" in page
        assert "Набросок уточнён моделью" in page
        assert fp.as_dict(root, "qs-2")["sketch_source"] == "llm"

    def test_set_sketch_without_a_draft_does_nothing(self, tmp_path):
        root = tmp_path / "projects"
        assert fp.set_sketch(root, "qs-3", sk.draft_sketch(IDEA)) is None

    def test_the_feed_does_not_erase_the_sharpened_sketch(self, tmp_path):
        root = tmp_path / "projects"
        fp.write_draft(root, "qs-4", IDEA)
        sharp = sk.draft_sketch(IDEA).model_copy(update={"source": "llm", "essence": "Новая суть"})
        fp.set_sketch(root, "qs-4", sharp)
        fp.record_step(root, "qs-4", "design", {"phase": "design"})
        page = fp.read_draft(root, "qs-4")
        assert "Новая суть" in page
        assert "Ход работы" in page
        assert fp.as_dict(root, "qs-4")["sketch_source"] == "llm"

    def test_the_sketch_never_lands_in_the_product_dir(self, tmp_path):
        root = tmp_path / "projects"
        product = root / "qs-5"
        product.mkdir(parents=True)
        fp.write_draft(root, "qs-5", IDEA)
        assert list(product.iterdir()) == []


# ---------------------------------------------------------------------------
# Роуты: /api/sketch
# ---------------------------------------------------------------------------

def _prepare_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_AUTO_APPROVE_GATES", "false")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_PRODUCT_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.chdir(tmp_path)


@contextmanager
def _client(tmp_path: Path, monkeypatch):
    _prepare_env(tmp_path, monkeypatch)
    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web import app as web_app

    try:
        with TestClient(web_app.app) as tc:
            yield tc
    finally:
        clear_settings_cache()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as tc:
        yield tc


class TestSketchRoutes:
    def test_the_sketch_answers_at_once(self, client):
        r = client.post("/api/sketch", json={"idea": IDEA})
        assert r.status_code == 200
        body = r.json()
        assert body["source"] == "draft"
        assert body["essence"].startswith("Что это:")
        assert len(body["benefits"]) >= 1
        assert body["elapsed_ms"] < 500

    def test_the_sketch_names_the_project_link_when_it_is_put_on_it(self, client, tmp_path):
        root = tmp_path / "projects"
        fp.write_draft(root, "qs-7", IDEA)
        r = client.post("/api/sketch", json={"idea": IDEA, "project_id": "qs-7"})
        assert r.status_code == 200
        body = r.json()
        assert body["stored"] is True
        assert body["preview_url"] == "/preview/qs-7/"
        assert "Что вы получите" in fp.read_draft(root, "qs-7")

    def test_putting_a_sketch_on_a_missing_draft_is_not_a_lie(self, client):
        r = client.post("/api/sketch", json={"idea": IDEA, "project_id": "qs-none"})
        assert r.status_code == 200
        assert r.json()["stored"] is False

    def test_an_empty_idea_is_refused(self, client):
        assert client.post("/api/sketch", json={"idea": ""}).status_code == 422
        assert client.post("/api/sketch", json={"idea": "   \n  "}).status_code == 400

    def test_a_mock_model_cannot_spoil_the_sketch(self, client):
        r = client.post("/api/sketch", json={"idea": IDEA, "enrich": True})
        assert r.status_code == 200
        body = r.json()
        # mock-модель не знает этой схемы — ответ остаётся черновым, и это сказано.
        assert body["source"] == "draft"
        assert body["benefits"]
        assert body["essence"].startswith("Что это:")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class TestSketchCli:
    def test_the_command_prints_the_sketch_as_json(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        from factory.config import clear_settings_cache

        clear_settings_cache()
        result = CliRunner().invoke(cli_app, ["sketch", IDEA, "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["source"] == "draft"
        assert payload["title"]
        assert payload["benefits"]

    def test_without_an_idea_the_command_stops(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from factory.cli import app as cli_app

        _prepare_env(tmp_path, monkeypatch)
        result = CliRunner().invoke(cli_app, ["sketch"])
        assert result.exit_code == 2
