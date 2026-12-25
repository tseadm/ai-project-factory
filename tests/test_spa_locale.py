"""L68: дашборд — английский интерфейс и адаптивная вёрстка.

Язык интерфейса — английский: в `index.html` не остаётся ни одной кириллической
буквы (заголовки, подписи, тосты, ошибки, комментарии), а числа и даты
форматируются в `en-US`. Раньше подписи были русскими, но `toLocaleString("ru-RU")`
всё равно давал русские разделители на английской машине — язык был не цельным.

Вёрстка адаптивная: вьюпорт в `<head>`, брейкпоинты 1180/1080/860/560, сетки
сжимаются (`minmax(min(100%, 330px), 1fr)`), широкие таблицы прокручиваются
внутри карточки, кнопки не меньше 36 px под палец, а при
`prefers-reduced-motion` анимации выключены.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CYRILLIC = re.compile(r"[\u0400-\u04FF]")


def _spa() -> str:
    from factory.web import app as app_mod

    return (Path(app_mod.__file__).parent / "static" / "index.html").read_text(
        encoding="utf-8"
    )


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Минимальный клиент: нужен только `GET /` (отдать SPA)."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


# ------------------------------------------------------------------ язык


def test_spa_is_english():
    html = _spa()
    assert 'lang="en"' in html
    assert CYRILLIC.search(html) is None, "в дашборде остались русские буквы"


def test_spa_formats_numbers_and_dates_in_english():
    html = _spa()
    assert 'toLocaleString("en-US"' in html
    assert "ru-RU" not in html


def test_spa_titles_and_nav_are_english():
    html = _spa()
    for label in (
        "Overview",
        "Gates",
        "Outreach",
        "Signals",
        "Metrics",
        "Account",
        "Settings",
    ):
        assert label in html, label
    assert "Control Room" in html
    assert "Human-in-the-loop" in html


def test_spa_keeps_the_honest_gate_wording():
    """Перевод не должен стирать предупреждение про гейты и деньги."""
    html = _spa()
    assert "Publishing and spending never happen without an approve on the gate" in html
    assert "one permission per recipient" in html


# ------------------------------------------------------------------ адаптивность


@pytest.mark.parametrize("width", ["1180px", "1080px", "860px", "560px"])
def test_spa_has_breakpoints(width):
    assert f"@media (max-width: {width})" in _spa()


def test_spa_declares_a_viewport_and_reduced_motion():
    html = _spa()
    assert 'name="viewport"' in html
    assert "width=device-width, initial-scale=1" in html
    assert "prefers-reduced-motion" in html


def test_spa_grids_cannot_overflow_a_narrow_screen():
    html = _spa()
    # minmax(min(100%, 330px), 1fr) — карточка потока сжимается, а не рвёт сетку.
    assert "minmax(min(100%, 330px), 1fr)" in html
    assert ".grid > * { min-width: 0; }" in html


def test_spa_tables_scroll_inside_their_cards():
    html = _spa()
    assert "table { min-width: 560px; }" in html
    assert "overflow:auto" in html


def test_spa_stacks_the_sidebar_and_wraps_the_topbar_on_mobile():
    html = _spa()
    assert "flex-direction: row; align-items: center;" in html
    assert ".nav button { padding: 8px 10px; white-space: nowrap; flex: 0 0 auto; }" in html
    assert ".topbar .spacer { display: none; }" in html
    assert ".search { flex: 1 1 240px; min-width: 0; }" in html


def test_spa_buttons_and_tables_are_thumb_friendly():
    html = _spa()
    assert "min-height: 36px;" in html
    assert "th, td { padding: 6px 8px; }" in html


# ------------------------------------------------------------------ не сломали


def test_spa_keeps_every_view_and_handler_after_the_translation():
    html = _spa()
    for view in (
        "overview",
        "gates",
        "outreach",
        "signals",
        "metrics",
        "account",
        "settings",
    ):
        assert f'data-view="{view}"' in html, view
        assert f'id="view-{view}"' in html, view
    for action in (
        "run-thread",
        "decide-gate",
        "open-thread",
        "save-access",
        "refresh-account",
        "copy-key",
        "logout",
        "toggle-theme",
    ):
        assert f'data-action="{action}"' in html, action


def test_spa_is_served_in_english(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert 'lang="en"' in resp.text
    assert CYRILLIC.search(resp.text) is None
    assert "@media (max-width: 560px)" in resp.text
    assert "AI Project Factory" in resp.text
