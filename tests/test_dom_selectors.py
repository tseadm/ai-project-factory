r"""L81: селекторы JS против разметки — классы и атрибуты, а не только id.

Живой прогон real-13 закрыл L80 честно: id сходились, битых ссылок не было,
браузер открывал страницу без ошибок — а доска оставалась пустой. Скрипт искал
колонки как `[data-status="…"]`, в разметке они были помечены `data-column`.
Проверка «id → id» такое не видит по построению, поэтому L81 добавляет сверку
селекторов: `querySelector`, `querySelectorAll`, `closest`, `matches` —
и их классы (`\.card`) и атрибуты (`[data-column="todo"]`).

Здесь проверяется:
  * разбор: `markup_index`, `js_selectors`, `_split_selector`, `_attrs_of`,
    `_classes_of`, `js_created_names`;
  * правило пропажи: имя класса/атрибута, которое скрипт создаёт сам, — не
    пропажа; значение атрибута, встречающееся в скрипте литералом, — тоже;
    динамика (`querySelector(sel)`, `'#row-' + i`, `${…}`) не сверяется;
  * `check_wiring` — `selectors_missing`/`selector_tokens` на дефекте real-13,
    чистота на исправленном продукте и на разметке соседней страницы;
  * `IndependentVerifier._check_wiring` — находка `error` и вердикт `failed`.
"""

from __future__ import annotations

from pathlib import Path

from factory.agents.verifier import IndependentVerifier
from factory.domain.verification import VerificationReport
from factory.services.dom_wiring import (
    _absent_tokens,
    _attrs_of,
    _classes_of,
    _selector_literal,
    _split_selector,
    check_wiring,
    js_created_names,
    js_selector_literals,
    js_selectors,
    markup_index,
)

# --------------------------------------------------------------- вспомогательное


def _project(tmp_path: Path) -> Path:
    wd = tmp_path / "proj"
    wd.mkdir(exist_ok=True)
    return wd


def _write(wd: Path, name: str, text: str) -> Path:
    path = wd / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _verifier(workdir: Path) -> IndependentVerifier:
    return IndependentVerifier(llm=None, workdir=workdir)


def _page(body: str) -> str:
    return f'<html><body>{body}<script src="app.js"></script></body></html>'


# ------------------------------------------------------------------ разбор разметки


def test_markup_index_collects_classes_attrs_and_values(tmp_path: Path) -> None:
    index = markup_index(
        '<div class="column wide" id="col-todo" data-column="todo">'
        '<span data-empty=""></span></div>'
    )

    assert index.classes == frozenset({"column", "wide"})
    assert index.ids == frozenset({"col-todo"})
    assert {"data-column", "data-empty", "class", "id"} <= index.attrs
    assert ("data-column", "todo") in index.attr_values


def test_markup_index_skips_template_placeholders() -> None:
    index = markup_index('<div class="card ${extra}" data-id="{{ id }}"></div>')

    assert index.classes == frozenset({"card"})
    assert ("data-id", "{{ id }}") not in index.attr_values
    assert ("class", "card ${extra}") not in index.attr_values


def test_markup_index_survives_broken_markup() -> None:
    index = markup_index('<div class="a" data-x="1"><span class="b"')

    assert "a" in index.classes


# --------------------------------------------------------------------- селекторы JS


def test_js_selectors_takes_all_four_lookup_methods() -> None:
    found = js_selectors(
        "document.querySelector('.card');\n"
        "document.querySelectorAll('[data-column]');\n"
        "event.target.closest('.column');\n"
        "el.matches('.is-open');\n"
    )

    assert found == [".card", "[data-column]", ".column", ".is-open"]


def test_js_selectors_skips_dynamic_arguments() -> None:
    found = js_selectors(
        "document.querySelector(selector);\n"
        "document.querySelector('#row-' + i);\n"
        "document.querySelector('.x' + suffix);\n"
        "document.querySelectorAll(section ? '.a' : '.b');\n"
    )

    assert found == []


def test_js_selectors_keeps_inner_quotes_of_an_attribute_selector() -> None:
    found = js_selectors('document.querySelector(\'.cards[data-column="todo"]\');')

    assert found == ['.cards[data-column="todo"]']


def test_js_selector_literals_drops_what_sits_inside_a_selector() -> None:
    literals = js_selector_literals(
        "document.querySelector('.cards[data-column=\"done\"]');\n"
        "const label = 'runtime-value';\n"
    )

    assert "runtime-value" in literals
    assert "done" not in literals


def test_selector_literal_requires_the_whole_argument() -> None:
    assert _selector_literal("'.card'") == ".card"
    assert _selector_literal('"[data-x]"') == "[data-x]"
    assert _selector_literal(".card") == ""
    assert _selector_literal("'.card' + i") == ""
    assert _selector_literal("''") == ""


def test_split_selector_keeps_commas_inside_quotes() -> None:
    assert _split_selector('.a, .b[x="1,2"], [data-x]') == [".a", '.b[x="1,2"]', "[data-x]"]


def test_attrs_of_reads_name_and_static_value() -> None:
    assert _attrs_of('[data-column="todo"]') == [("data-column", "todo")]
    assert _attrs_of("[data-column]") == [("data-column", "")]
    assert _attrs_of("[disabled]") == [("disabled", "")]
    assert _attrs_of(".card") == []


def test_attrs_of_blanks_a_value_that_arrives_at_runtime() -> None:
    assert _attrs_of('[data-column="${status}"]') == [("data-column", "")]
    assert _attrs_of("[data-id='{{ id }}']") == [("data-id", "")]


def test_classes_of_ignores_attribute_names_and_quoted_values() -> None:
    assert _classes_of(".card.is-done") == ["card", "is-done"]
    assert _classes_of('.cards[data-column="a.b"]') == ["cards"]
    assert _classes_of("[data-status]") == []


# -------------------------------------------------- имена, которые скрипт создаёт сам


def test_js_created_names_covers_the_five_ways_to_create_markup() -> None:
    names = js_created_names(
        "card.setAttribute('data-task-id', task.id);\n"
        "container.dataset.dndBound = 'true';\n"
        "container.classList.add('drag-over');\n"
        "node.className = 'card is-dragging';\n"
        "const html = '<div class=\"empty-hint\"></div>';\n"
    )

    assert {"data-task-id", "data-dnd-bound", "drag-over", "card", "is-dragging"} <= names
    assert "empty-hint" in names


def test_js_created_names_ignores_plain_literals() -> None:
    names = js_created_names("const label = getAttribute('data-status'); const x = 'todo';")

    assert "data-status" not in names


# ------------------------------------------------------------------- правило пропажи


def test_absent_tokens_names_the_missing_attribute() -> None:
    markup = markup_index(
        '<div class="column"><div class="cards" data-column="todo"></div></div>'
    )

    assert _absent_tokens('[data-status]', markup, set(), set()) == ["атрибут data-status"]
    assert _absent_tokens('.cards[data-status="${s}"]', markup, set(), set()) == [
        "атрибут data-status"
    ]


def test_absent_tokens_is_quiet_when_markup_has_the_pair() -> None:
    markup = markup_index('<div class="column"><div class="cards" data-column="todo"></div></div>')

    assert _absent_tokens('.cards[data-column="todo"]', markup, set(), set()) == []
    assert _absent_tokens('.cards[data-column="${s}"]', markup, set(), set()) == []


def test_absent_tokens_reports_a_value_missing_from_markup() -> None:
    markup = markup_index(
        '<div class="column"><div class="cards" data-column="todo"></div></div>'
    )

    absent = _absent_tokens('.cards[data-column="done"]', markup, set(), set())

    assert absent == ["data-column=done"]


def test_absent_tokens_skips_a_value_that_the_script_sets_itself() -> None:
    markup = markup_index(
        '<div class="column"><div class="cards" data-column="todo"></div></div>'
    )

    absent = _absent_tokens('.cards[data-column="done"]', markup, set(), {"done"})

    assert absent == []


def test_absent_tokens_skips_a_class_the_script_creates() -> None:
    markup = markup_index('<div class="column"></div>')

    assert _absent_tokens(".dragging", markup, {"dragging"}, set()) == []
    assert _absent_tokens(".ghost", markup, {"dragging"}, set()) == [".ghost"]


def test_absent_tokens_ignores_an_id_selector() -> None:
    markup = markup_index('<div id="app"></div>')

    assert _absent_tokens("#app", markup, set(), set()) == []


# ------------------------------------------------------------- сверка по продукту


def test_a_wired_board_is_clean(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd,
        "index.html",
        _page(
            '<div class="column" id="col-todo" data-column="todo">'
            '<div class="cards" data-column="todo"></div></div>'
        ),
    )
    _write(
        wd,
        "app.js",
        "const box = document.querySelector('.cards[data-column=\"todo\"]');\n"
        "box.classList.add('drag-over');\n"
        "box.setAttribute('data-bound', 'true');\n",
    )

    report = check_wiring(wd)

    assert report.selectors_missing == {}
    assert report.ok is True


def test_the_real_13_defect_is_an_error(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd,
        "index.html",
        _page('<div class="column"><div class="cards" data-column="todo"></div></div>'),
    )
    _write(
        wd,
        "app.js",
        "function renderBoard() {\n"
        "  const box = document.querySelector(`.cards[data-status=\"${status}\"]`);\n"
        "  return box;\n"
        "}\n",
    )

    report = check_wiring(wd)

    assert report.selectors_missing == {
        '.cards[data-status="${status}"]': ("index.html",),
    }
    assert report.selector_tokens == {
        '.cards[data-status="${status}"]': ("атрибут data-status",),
    }
    assert report.ok is False


def test_closest_with_a_missing_attribute_is_an_error(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", _page('<div class="column" data-column="todo"></div>'))
    _write(wd, "app.js", "const column = container.closest('[data-status]');\n")

    report = check_wiring(wd)

    assert list(report.selectors_missing) == ["[data-status]"]
    assert report.ok is False


def test_a_class_created_by_the_script_is_not_a_missing_selector(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", _page('<div class="column"></div>'))
    _write(
        wd,
        "app.js",
        "card.classList.add('dragging');\n"
        "const ghost = document.querySelector('.dragging');\n",
    )

    report = check_wiring(wd)

    assert report.selectors_missing == {}
    assert report.ok is True


def test_a_name_from_a_template_string_is_not_a_missing_selector(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", _page('<div class="column"></div>'))
    _write(
        wd,
        "app.js",
        "container.dataset.dndBound = 'true';\n"
        "const bound = document.querySelector('[data-dnd-bound]');\n",
    )

    report = check_wiring(wd)

    assert report.selectors_missing == {}


def test_a_dynamic_selector_is_not_checked(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", _page('<div class="column"></div>'))
    _write(
        wd,
        "app.js",
        "document.querySelector(selector);\n"
        "document.querySelector('#row-' + index);\n",
    )

    report = check_wiring(wd)

    assert report.selectors_missing == {}


def test_a_value_quoted_inside_the_selector_is_still_checked(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd,
        "index.html",
        _page('<div class="column"><div class="cards" data-column="todo"></div></div>'),
    )
    _write(wd, "app.js", "document.querySelector('.cards[data-column=\"done\"]');\n")

    report = check_wiring(wd)

    assert report.selector_tokens == {
        '.cards[data-column="done"]': ("data-column=done",),
    }
    assert report.ok is False


def test_markup_of_a_neighbour_page_counts(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd,
        "index.html",
        '<html><body><script src="app.js"></script></body></html>',
    )
    _write(wd, "other.html", '<html><body><div data-status="todo"></div></body></html>')
    _write(wd, "app.js", "document.querySelectorAll('[data-status]');\n")

    report = check_wiring(wd)

    assert report.selectors_missing == {}


def test_selector_gap_is_printed_in_the_report_lines(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", _page('<div class="column" data-column="todo"></div>'))
    _write(wd, "app.js", "document.querySelector('[data-status]');\n")

    lines = check_wiring(wd).as_lines()

    assert "селекторов без разметки: [data-status]" in lines[3]


# ------------------------------------------------------------------ вердикт и отчёт


def test_verifier_fails_the_verdict_on_a_missing_selector(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(wd, "index.html", _page('<div class="column" data-column="todo"></div>'))
    _write(wd, "app.js", "document.querySelector('[data-status]');\n")
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_wiring(report)

    errors = [f for f in report.findings if f.severity == "error"]
    assert len(errors) == 1
    assert errors[0].title == "JS ищет элемент по селектору, которого нет в разметке"
    assert "data-status" in errors[0].detail
    assert errors[0].file == "index.html"
    assert report.compute_verdict().verdict == "failed"


def test_verifier_passes_a_board_whose_selectors_find_markup(tmp_path: Path) -> None:
    wd = _project(tmp_path)
    _write(
        wd,
        "index.html",
        _page('<div class="column"><div class="cards" data-column="todo"></div></div>'),
    )
    _write(
        wd,
        "app.js",
        "const box = document.querySelector('.cards[data-column=\"todo\"]');\n"
        "box.classList.add('drag-over');\n",
    )
    report = VerificationReport(project_id="p")

    _verifier(wd)._check_wiring(report)

    assert [f for f in report.findings if f.severity == "error"] == []
    assert report.compute_verdict().verdict == "passed"
