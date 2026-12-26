"""L92: визуальный редактор продукта — перетащить блок вместо «написать в чат».

Проверяем детерминированную половину петли: свой парсер разметки с roundtrip,
дерево блоков и селекторы, шесть операций (`move`, `text`, `style`, `delete`,
`duplicate`, `insert`) вместе с отказами, ход редактора (дифф → проверки →
превью → история → откат), страницу `/edit/<id>` и веб-маршруты.

HTML-сущности в этом файле собираются из частей (`AMP`, `LT`, `GT`): так
ожидание не зависит от того, как редактор обошёлся с литералом.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.services import chat_edit as ce
from factory.services import visual_edit as ve

AMP = "&" + "amp;"
LT = "&" + "lt;"
GT = "&" + "gt;"

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Parts shop</title>
</head>
<body>
<main id="root">
  <section class="card" id="first">
    <h2>One</h2>
    <p>text one</p>
  </section>
  <section class="card" id="second">
    <h2>Two</h2>
    <p>text two</p>
  </section>
  <button id="add" class="primary">Add</button>
</main>
<script src="app.js"></script>
</body>
</html>
"""

APP = 'document.getElementById("add").addEventListener("click", function () {});\n'


def _seed(tmp_path: Path, name: str = "veprod") -> Path:
    root = tmp_path / "projects" / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(PAGE, encoding="utf-8")
    (root / "app.js").write_text(APP, encoding="utf-8")
    return root


# --------------------------------------------------------------- парсер разметки


class TestParser:
    def test_a_full_page_roundtrips_byte_for_byte(self):
        assert ve.render(ve.parse_html(PAGE)) == PAGE

    def test_the_editor_page_roundtrips(self, tmp_path):
        html = ve.page(tmp_path, "veprod")
        assert ve.render(ve.parse_html(html)) == html

    def test_script_body_is_not_markup(self):
        text = "<div><script>if (a < b && c > d) { x = \"<p>\"; }</script></div>"
        root = ve.parse_html(text)
        assert ve.render(root) == text
        script, _parent = ve.find_element(root, "script")
        assert len(script.children) == 1

    def test_void_and_self_closed_tags_roundtrip(self):
        text = '<p>a<br>b<img src="x.png"><input id="q"/></p>'
        assert ve.render(ve.parse_html(text)) == text

    def test_a_comment_survives(self):
        text = "<div><!-- keep me --><p>x</p></div>"
        assert ve.render(ve.parse_html(text)) == text

    def test_an_angle_bracket_inside_an_attribute_does_not_end_the_tag(self):
        text = '<button title="a > b" data-x="1">Go</button>'
        root = ve.parse_html(text)
        el, _parent = ve.find_element(root, "button")
        assert el.attrs["title"] == "a > b"
        assert ve.render(root) == text

    def test_text_without_a_wrapping_element_is_kept(self):
        text = "plain text<div>x</div>tail"
        assert ve.render(ve.parse_html(text)) == text

    def test_an_unclosed_element_still_renders(self):
        text = "<div><p>one"
        assert ve.render(ve.parse_html(text)) == text

    def test_a_stray_closing_tag_stays_text(self):
        text = "<p>x</p></div>"
        assert ve.render(ve.parse_html(text)) == text


# ------------------------------------------------------------- блоки и селекторы


class TestOutline:
    def test_blocks_carry_selectors_and_keep_the_order(self):
        blocks = ve.outline(ve.parse_html(PAGE))
        selectors = [b.selector for b in blocks]
        assert "#root" in selectors
        assert "#first" in selectors
        assert "#add" in selectors
        assert selectors.index("#first") < selectors.index("#second")

    def test_an_element_without_an_id_gets_a_numbered_selector(self):
        blocks = ve.outline(ve.parse_html(PAGE))
        pairs = [b.selector for b in blocks if b.tag == "h2"]
        assert pairs[0] == "h2:nth(0)"
        assert pairs[1] == "h2:nth(1)"

    def test_only_visible_text_is_read(self):
        text = '<div id="box"><script>var a = 1;</script><p>Visible</p></div>'
        block = [b for b in ve.outline(ve.parse_html(text)) if b.id == "box"][0]
        assert block.text == "Visible"

    def test_a_long_text_is_cut_with_an_ellipsis(self):
        blocks = ve.outline(ve.parse_html(f'<p id="long">{"word " * 80}</p>'))
        assert blocks[0].text.endswith("…")
        assert len(blocks[0].text) == ve.MAX_TEXT + 1

    def test_the_limit_is_honoured(self):
        assert len(ve.outline(ve.parse_html(PAGE), limit=3)) == 3

    def test_only_block_tags_are_listed(self):
        blocks = ve.outline(ve.parse_html(PAGE))
        assert {b.tag for b in blocks} <= ve.BLOCK_TAGS
        assert "title" not in {b.tag for b in blocks}

    def test_roles_and_depth_describe_the_tree(self):
        blocks = ve.outline(ve.parse_html(PAGE))
        add = [b for b in blocks if b.id == "add"][0]
        root = [b for b in blocks if b.id == "root"][0]
        assert add.role == "button"
        assert add.depth > root.depth

    def test_a_block_serialises_to_the_panel_fields(self):
        block = ve.outline(ve.parse_html(PAGE))[0]
        assert set(block.as_dict()) == {
            "selector", "tag", "id", "cls", "role", "text", "depth",
        }


class TestSelectors:
    def test_an_id_selector_returns_the_element_and_its_parent(self):
        el, parent = ve.find_element(ve.parse_html(PAGE), "#first")
        assert el.tag == "section"
        assert parent.attrs.get("id") == "root"

    def test_a_tag_class_nth_selector_lands_on_the_right_block(self):
        el, _parent = ve.find_element(ve.parse_html(PAGE), "section.card:nth(1)")
        assert el.attrs["id"] == "second"

    def test_a_bare_tag_selector_takes_the_first_match(self):
        el, _parent = ve.find_element(ve.parse_html(PAGE), "button")
        assert el.attrs["id"] == "add"

    def test_empty_and_broken_selectors_find_nothing(self):
        root = ve.parse_html(PAGE)
        assert ve.find_element(root, "") is None
        assert ve.find_element(root, "#") is None
        assert ve.find_element(root, "%%") is None

    def test_selector_of_roundtrips_for_every_element(self):
        root = ve.parse_html(PAGE)
        for el, _parent in ve._iter_elements(root):
            selector = ve.selector_of(root, el)
            found = ve.find_element(root, selector)
            assert found is not None
            assert found[0] is el

    def test_selector_of_prefers_the_id(self):
        root = ve.parse_html(PAGE)
        el, _parent = ve.find_element(root, "#second")
        assert ve.selector_of(root, el) == "#second"

    def test_selector_of_a_stranger_is_empty(self):
        root = ve.parse_html(PAGE)
        other = ve.parse_html("<p>x</p>")
        stranger = [c for c in other.children if isinstance(c, ve._El)][0]
        assert ve.selector_of(root, stranger) == ""


# ----------------------------------------------------------------------- операции


class TestMove:
    def test_after_puts_the_block_behind_the_anchor(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "move", {"target": "#first", "after": "#second"})
        assert ok is True
        assert "#first" in note
        text = ve.render(root)
        assert text.index('id="second"') < text.index('id="first"')

    def test_before_puts_the_block_in_front_of_the_anchor(self):
        root = ve.parse_html(PAGE)
        ok, _note = ve.apply_one(root, "move", {"target": "#second", "before": "#first"})
        assert ok is True
        text = ve.render(root)
        assert text.index('id="second"') < text.index('id="first"')

    def test_move_needs_a_place_to_go(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "move", {"target": "#first"})
        assert ok is False
        assert "before" in note

    def test_moving_between_containers_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "move", {"target": "#add", "after": "#root"})
        assert ok is False
        assert "контейнер" in note

    def test_moving_onto_itself_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "move", {"target": "#first", "after": "#first"})
        assert ok is False
        assert "один и тот же" in note

    def test_an_unknown_anchor_is_reported(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "move", {"target": "#first", "after": "#nope"})
        assert ok is False
        assert "якорь" in note

    def test_an_unknown_target_is_reported(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "move", {"target": "#nope", "after": "#first"})
        assert ok is False
        assert "не найден" in note


class TestText:
    def test_the_content_is_rewritten(self):
        root = ve.parse_html(PAGE)
        ok, _note = ve.apply_one(root, "text", {"target": "#add", "value": "Buy now"})
        assert ok is True
        assert "Buy now" in ve.render(root)

    def test_the_text_key_works_as_well_as_value(self):
        root = ve.parse_html(PAGE)
        ok, _note = ve.apply_one(root, "text", {"target": "#add", "text": "Buy now"})
        assert ok is True
        assert "Buy now" in ve.render(root)

    def test_markup_in_the_text_is_escaped(self):
        root = ve.parse_html(PAGE)
        ve.apply_one(root, "text", {"target": "#add", "value": "<b>bold</b>"})
        out = ve.render(root)
        assert "<b>" not in out
        assert LT + "b" + GT + "bold" + LT + "/b" + GT in out

    def test_the_note_counts_the_nested_tags_it_replaced(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "text", {"target": "#first", "value": "Clean"})
        assert ok is True
        assert "вложенных тегов: 2" in note

    def test_an_empty_value_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "text", {"target": "#add", "value": "   "})
        assert ok is False
        assert "value" in note

    def test_a_void_element_has_no_content_to_rewrite(self):
        root = ve.parse_html('<p><img id="pic" src="a.png"></p>')
        ok, note = ve.apply_one(root, "text", {"target": "#pic", "value": "x"})
        assert ok is False
        assert "содержимого" in note


class TestStyle:
    def test_a_colour_lands_in_the_style_attribute(self):
        root = ve.parse_html(PAGE)
        ok, _note = ve.apply_one(
            root, "style", {"target": "#add", "set": {"background-color": "#4f46e5"}},
        )
        assert ok is True
        assert 'style="background-color: #4f46e5"' in ve.render(root)

    def test_an_existing_style_is_merged_not_overwritten(self):
        root = ve.parse_html('<p id="t" style="color: red">x</p>')
        ve.apply_one(root, "style", {"target": "#t", "set": {"font-size": "18px"}})
        el, _parent = ve.find_element(root, "#t")
        assert el.attrs["style"] == "color: red; font-size: 18px"

    def test_an_empty_value_removes_the_property(self):
        root = ve.parse_html('<p id="t" style="color: red">x</p>')
        ok, _note = ve.apply_one(root, "style", {"target": "#t", "set": {"color": ""}})
        assert ok is True
        el, _parent = ve.find_element(root, "#t")
        assert "style" not in el.attrs

    def test_a_property_outside_the_whitelist_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "style", {"target": "#add", "set": {"content": "x"}})
        assert ok is False
        assert "белого списка" in note

    def test_injection_in_a_value_is_refused(self):
        root = ve.parse_html(PAGE)
        bad = "red; background-image: url(//evil.example/x.png)"
        ok, note = ve.apply_one(root, "style", {"target": "#add", "set": {"color": bad}})
        assert ok is False
        assert "недопустимо" in note

    def test_a_style_without_a_set_map_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "style", {"target": "#add"})
        assert ok is False
        assert "set" in note

    def test_a_missing_target_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "style", {"target": "#nope", "set": {"color": "red"}})
        assert ok is False
        assert "не найден" in note


class TestDelete:
    def test_the_block_disappears(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "delete", {"target": "#second"})
        assert ok is True
        assert "удалён" in note
        assert "text two" not in ve.render(root)
        assert ve.find_element(root, "#second") is None

    def test_deleting_a_missing_block_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, _note = ve.apply_one(root, "delete", {"target": "#nope"})
        assert ok is False


class TestDuplicate:
    def test_the_copy_takes_its_own_id(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "duplicate", {"target": "#add"})
        assert ok is True
        assert "дубликат" in note
        assert ve.find_element(root, "#add-copy") is not None
        assert ve.render(root).count("Add</button>") == 2

    def test_a_second_copy_is_numbered(self):
        root = ve.parse_html(PAGE)
        ve.apply_one(root, "duplicate", {"target": "#add"})
        ve.apply_one(root, "duplicate", {"target": "#add"})
        assert ve.find_element(root, "#add-copy2") is not None

    def test_nested_ids_are_renamed_too(self):
        root = ve.parse_html('<section id="box"><p id="inner">x</p></section>')
        ve.apply_one(root, "duplicate", {"target": "#box"})
        assert ve.find_element(root, "#box-copy") is not None
        assert ve.find_element(root, "#inner-copy") is not None


class TestInsert:
    def test_after_adds_a_sibling_behind_the_anchor(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(
            root, "insert", {"after": "#add", "html": '<p id="hint">Hi</p>'},
        )
        assert ok is True
        assert "после #add" in note
        out = ve.render(root)
        assert out.index('id="add"') < out.index('id="hint"')

    def test_before_adds_a_sibling_in_front_of_the_anchor(self):
        root = ve.parse_html(PAGE)
        ok, _note = ve.apply_one(
            root, "insert", {"before": "#first", "html": '<div id="top">Top</div>'},
        )
        assert ok is True
        out = ve.render(root)
        assert out.index('id="top"') < out.index('id="first"')

    def test_inside_appends_the_children(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(
            root, "insert", {"inside": "#first", "html": "<p>Inner</p>"},
        )
        assert ok is True
        assert "внутрь #first" in note
        out = ve.render(root)
        assert out.index("text one") < out.index("Inner")

    def test_a_script_fragment_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(
            root, "insert", {"after": "#add", "html": "<script>alert(1)</script>"},
        )
        assert ok is False
        assert "вне разрешённых" in note

    def test_an_on_event_handler_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(
            root, "insert", {"after": "#add", "html": '<button onclick="steal()">x</button>'},
        )
        assert ok is False
        assert "обработчик" in note

    def test_a_javascript_link_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(
            root, "insert", {"after": "#add", "html": '<a href="javascript:alert(1)">x</a>'},
        )
        assert ok is False
        assert "javascript" in note

    def test_unclosed_markup_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(
            root, "insert", {"after": "#add", "html": "<div><p>open"},
        )
        assert ok is False
        assert "не закрыты" in note

    def test_a_fragment_without_tags_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "insert", {"after": "#add", "html": "just words"})
        assert ok is False
        assert "нет ни одного тега" in note

    def test_a_huge_fragment_is_refused(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(
            root, "insert", {"after": "#add", "html": "<p>" + "x" * 4001 + "</p>"},
        )
        assert ok is False
        assert "4000" in note

    def test_insert_needs_a_place(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "insert", {"html": "<p>x</p>"})
        assert ok is False
        assert "after" in note

    def test_insert_needs_markup(self):
        root = ve.parse_html(PAGE)
        ok, note = ve.apply_one(root, "insert", {"after": "#add"})
        assert ok is False
        assert "html" in note


def test_the_six_operations_are_named():
    assert ve.OPS == ("move", "text", "style", "delete", "duplicate", "insert")


def test_an_unknown_operation_is_reported():
    root = ve.parse_html(PAGE)
    ok, note = ve.apply_one(root, "fly", {"target": "#add"})
    assert ok is False
    assert "неизвестная" in note


# ---------------------------------------------------------------- ход редактора


class TestApplyOps:
    def _run(self, tmp_path: Path, ops: list[dict], **kwargs: object):
        return ve.apply_ops(tmp_path / "projects", "veprod", ops, **kwargs)

    def test_a_move_rewrites_the_file_and_returns_the_preview(self, tmp_path):
        root = _seed(tmp_path)
        result = self._run(tmp_path, [{"op": "move", "target": "#first", "after": "#second"}])
        assert result.ok is True
        assert result.changed == ["index.html"]
        assert result.preview_url == "/preview/veprod/"
        assert result.deploy["status"] == "skipped"
        assert result.file == "index.html"
        assert result.ops and result.ops[0].startswith("move")
        assert result.backup
        assert result.changes and result.changes[0].diff
        text = (root / "index.html").read_text(encoding="utf-8")
        assert text.index('id="second"') < text.index('id="first"')

    def test_the_turn_is_stored_in_the_history(self, tmp_path):
        _seed(tmp_path)
        self._run(tmp_path, [{"op": "text", "target": "#add", "value": "Buy"}])
        turns = ce.load_history(tmp_path / "projects" / "veprod")
        assert len(turns) == 1
        assert turns[0]["file"] == "index.html"
        assert turns[0]["ops"]

    def test_the_last_turn_can_be_undone(self, tmp_path):
        root = _seed(tmp_path)
        self._run(tmp_path, [{"op": "text", "target": "#add", "value": "Buy"}])
        assert "Buy" in (root / "index.html").read_text(encoding="utf-8")
        out = ce.revert_last(root)
        assert out["restored"] == ["index.html"]
        assert (root / "index.html").read_text(encoding="utf-8") == PAGE

    def test_the_wiring_check_reports_a_removed_button(self, tmp_path):
        _seed(tmp_path)
        result = self._run(tmp_path, [{"op": "delete", "target": "#add"}])
        assert result.ok is True
        assert any("add" in line for line in result.wiring)

    def test_a_refused_operation_leaves_the_file_untouched(self, tmp_path):
        root = _seed(tmp_path)
        result = self._run(tmp_path, [
            {"op": "insert", "after": "#add", "html": "<script>alert(1)</script>"},
        ])
        assert result.ok is False
        assert "вне разрешённых" in result.errors[0]
        assert result.changed == []
        assert (root / "index.html").read_text(encoding="utf-8") == PAGE

    def test_an_unknown_kind_is_reported(self, tmp_path):
        _seed(tmp_path)
        result = self._run(tmp_path, [{"op": "fly", "target": "#add"}])
        assert result.ok is False
        assert "неизвестный вид" in result.errors[0]

    def test_no_operations_is_an_error(self, tmp_path):
        _seed(tmp_path)
        result = self._run(tmp_path, [])
        assert result.ok is False
        assert "нет операций" in result.errors[0]

    def test_the_number_of_operations_is_capped(self, tmp_path):
        _seed(tmp_path)
        many = [{"op": "style", "target": "#add", "set": {"color": "#111111"}}] * 40
        result = self._run(tmp_path, many)
        assert result.message == "операций: 40"
        assert len(result.ops) == ve.MAX_OPS

    def test_a_missing_project_is_reported(self, tmp_path):
        result = ve.apply_ops(
            tmp_path / "projects", "nope", [{"op": "delete", "target": "#add"}],
        )
        assert result.ok is False
        assert "не найден" in result.errors[0]

    def test_only_html_files_are_edited(self, tmp_path):
        _seed(tmp_path)
        result = self._run(tmp_path, [{"op": "delete", "target": "#add"}], file="app.js")
        assert result.ok is False
        assert "только HTML" in result.errors[0]

    def test_a_missing_file_is_reported(self, tmp_path):
        _seed(tmp_path)
        result = self._run(
            tmp_path, [{"op": "delete", "target": "#add"}], file="page.html",
        )
        assert result.ok is False
        assert "не найден в продукте" in result.errors[0]

    def test_a_turn_without_a_real_change_does_not_touch_the_file(self, tmp_path):
        root = _seed(tmp_path)
        op = {"op": "style", "target": "#add", "set": {"color": "#111111"}}
        assert self._run(tmp_path, [op]).changed == ["index.html"]
        before = (root / "index.html").read_text(encoding="utf-8")
        result = self._run(tmp_path, [op], deploy=True)
        assert result.changed == []
        assert result.deploy == {"status": "skipped", "reason": "no_changes"}
        assert (root / "index.html").read_text(encoding="utf-8") == before

    def test_deploy_without_a_hosting_token_is_honest(self, tmp_path):
        _seed(tmp_path)
        result = self._run(
            tmp_path, [{"op": "text", "target": "#add", "value": "Buy"}], deploy=True,
        )
        assert result.deploy == {"status": "skipped", "reason": "no_hosting_token"}


# ------------------------------------------------------------------- снимок панели


class TestOutlinePayload:
    def test_a_missing_project_is_not_ready(self, tmp_path):
        payload = ve.outline_payload(tmp_path, "nope")
        assert payload["ready"] is False
        assert payload["blocks"] == []
        assert payload["preview_url"] == ""

    def test_a_seeded_project_returns_blocks_and_the_preview(self, tmp_path):
        _seed(tmp_path)
        payload = ve.outline_payload(tmp_path / "projects", "veprod")
        assert payload["ready"] is True
        assert payload["entry"] == "index.html"
        assert payload["file"] == "index.html"
        assert payload["preview_url"] == "/preview/veprod/"
        assert "#add" in [b["selector"] for b in payload["blocks"]]

    def test_an_explicit_file_is_read(self, tmp_path):
        root = _seed(tmp_path)
        (root / "about.html").write_text(
            '<main id="about"><h1>About</h1></main>', encoding="utf-8",
        )
        payload = ve.outline_payload(
            tmp_path / "projects", "veprod", file="about.html",
        )
        assert payload["file"] == "about.html"
        assert "#about" in [b["selector"] for b in payload["blocks"]]


# ----------------------------------------------------------------------- страница


class TestPage:
    def test_the_panel_and_the_live_preview_are_on_the_page(self, tmp_path):
        _seed(tmp_path)
        html = ve.page(tmp_path / "projects", "veprod")
        assert html.startswith("<!DOCTYPE html>")
        assert 'id="ve-list"' in html
        assert 'id="ve-frame"' in html
        assert 'src="/preview/veprod/"' in html
        assert "__PROJECT__" not in html
        assert "__PREVIEW_URL__" not in html

    def test_the_page_posts_to_the_visual_api(self, tmp_path):
        _seed(tmp_path)
        html = ve.page(tmp_path / "projects", "veprod")
        assert "/api/visual/apply" in html
        assert "/api/visual/" in html

    def test_without_a_product_the_page_says_so(self, tmp_path):
        html = ve.page(tmp_path, "nope")
        assert "No preview yet" in html

    def test_the_project_id_is_escaped(self, tmp_path):
        html = ve.page(tmp_path, 'x"><img src=x onerror=alert(1)>')
        assert "<img src=x" not in html


# ----------------------------------------------------------------------- веб-слой


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Изолированный TestClient: mock-LLM и свой workdir."""
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


class TestWeb:
    def test_the_outline_endpoint_lists_the_blocks(self, client, tmp_path):
        _seed(tmp_path)
        r = client.get("/api/visual/veprod")
        assert r.status_code == 200
        body = r.json()
        assert body["ready"] is True
        assert "#add" in [b["selector"] for b in body["blocks"]]

    def test_the_outline_endpoint_is_honest_for_a_missing_project(self, client):
        r = client.get("/api/visual/nope")
        assert r.status_code == 200
        assert r.json()["ready"] is False

    def test_apply_rewrites_the_product_and_keeps_the_preview_url(self, client, tmp_path):
        _seed(tmp_path)
        r = client.post("/api/visual/apply", json={
            "project_id": "veprod",
            "ops": [{"op": "text", "target": "#add", "value": "Order now"}],
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["changed"] == ["index.html"]
        assert body["preview_url"] == "/preview/veprod/"
        page = client.get("/preview/veprod/index.html")
        assert page.status_code == 200
        assert "Order now" in page.text

    def test_an_unsafe_insert_is_refused_through_the_api(self, client, tmp_path):
        _seed(tmp_path)
        r = client.post("/api/visual/apply", json={
            "project_id": "veprod",
            "ops": [{"op": "insert", "after": "#add", "html": "<script>alert(1)</script>"}],
        })
        assert r.status_code == 200
        assert r.json()["ok"] is False
        text = (tmp_path / "projects" / "veprod" / "index.html").read_text(encoding="utf-8")
        assert text == PAGE

    def test_the_operation_list_is_capped_by_the_schema(self, client):
        ops = [{"op": "delete", "target": "#nope"}] * 30
        r = client.post("/api/visual/apply", json={"project_id": "veprod", "ops": ops})
        assert r.status_code == 422

    def test_the_editor_page_is_served(self, client, tmp_path):
        _seed(tmp_path)
        r = client.get("/edit/veprod")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert "Visual editor" in r.text

    def test_the_spa_has_the_visual_editor_card(self):
        from factory.web import app as app_mod

        html = (Path(app_mod.__file__).parent / "static" / "index.html").read_text(
            encoding="utf-8",
        )
        assert 'data-action="ve-open"' in html
        assert 'id="ve-project"' in html
        assert "/edit/" in html
