"""Переносимость test_spec: BSD grep на macOS не принимает паттерн с «--».

Регрессия real-1/T3: `grep -Eq "--primary: *#2563EB" style.css` падал с
`unrecognized option`, задача помечалась failed при верном CSS.
"""

from __future__ import annotations

import subprocess

from factory.services.test_spec import harden_test_spec, relax_design_literals


def test_grep_pattern_with_dashes_passes(tmp_path):
    (tmp_path / "style.css").write_text(
        ":root {\n  --primary: #2563EB;\n  --primary-dark: #1D4ED8;\n}\n",
        encoding="utf-8",
    )
    command = 'grep -Eq "--primary: *#2563EB" style.css'
    relaxed = harden_test_spec(command)
    assert relaxed == 'grep -Eq -- "--primary: *#2563EB" style.css'

    r = subprocess.run(relaxed, cwd=tmp_path, shell=True, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_hardening_is_idempotent():
    once = harden_test_spec('grep -Eq "--x" file')
    assert harden_test_spec(once) == once


def test_egrep_and_multiple_flags():
    assert harden_test_spec('egrep -q "^-" f') == 'egrep -q -- "^-" f'
    assert harden_test_spec('grep -r -n "x" src') == 'grep -r -n -- "x" src'


def test_unquoted_pattern_is_untouched():
    command = "grep -q foo bar.txt"
    assert harden_test_spec(command) == command


def test_design_tokens_pass_after_relaxation(tmp_path):
    """h1{font-size:var(--font-size-h1)} при токене 48px — не ложный провал."""
    (tmp_path / "style.css").write_text(
        ":root {\n  --font-size-h1: 48px;\n}\nh1 { font-size: var(--font-size-h1); }\n",
        encoding="utf-8",
    )
    command = "grep -q 'h1.*font-size: 48px' style.css"
    strict = subprocess.run(harden_test_spec(command), cwd=tmp_path, shell=True)
    assert strict.returncode != 0
    relaxed = relax_design_literals(command)
    assert relaxed == "grep -q '48px' style.css"
    assert subprocess.run(relaxed, cwd=tmp_path, shell=True).returncode == 0


def test_design_relaxation_keeps_non_css_checks():
    command = "grep -q 'id=\"booking\"' index.html"
    assert relax_design_literals(command) == command
