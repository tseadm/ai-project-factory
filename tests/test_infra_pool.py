"""Пул инфраструктуры фабрики (L77): «всё включено» без токенов владельца.

Проверяем главное обещание L77: продукт-приложение получает готовую базу и
ключи **с первой минуты**, не спрашивая токенов у человека. Для этого фабрика
держит свой пул слотов: владелец наполняет его один раз, а забег выдаёт
свободный слот продукту. Пул — файл с секретами (0600, вне git), выдача
атомарна между процессами, наружу идут только числа.
"""

from __future__ import annotations

import json
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from factory.services import infra_pool, infra_provision
from factory.services.infra_pool import Slot
from factory.services.infra_provision import InfraResult, ensure

DB = "postgresql://u:p@db.example.test:5432/postgres"
API = "https://ref.supabase.co"
ANON = "anon-key-value"
SERVICE = "service-key-value"


# ------------------------------------------------------------------ helpers


def _settings(tmp_path: Path, **over: Any) -> SimpleNamespace:
    """Настройки пула: свой каталог секретов и никаких токенов провайдера."""
    base: dict[str, Any] = {
        "infra_path": tmp_path / "infra",
        "supabase_access_token": "",
        "supabase_org_id": "",
        "supabase_region": "eu-central-1",
        "supabase_db_pass": "",
    }
    base.update(over)
    return SimpleNamespace(**base)


def _with_keys(tmp_path: Path, **over: Any) -> SimpleNamespace:
    """Настройки с токенами Supabase (провижининг включён)."""
    return _settings(
        tmp_path,
        supabase_access_token="sbp_tok",
        supabase_org_id="org-1",
        **over,
    )


def _add(settings: Any, **over: Any) -> Slot:
    """Положить в пул годный слот (по умолчанию — база, API и ключ)."""
    kwargs: dict[str, Any] = {
        "db_url": DB,
        "api_url": API,
        "anon_key": ANON,
        "project_ref": "ref-1",
    }
    kwargs.update(over)
    slot = infra_pool.add(settings, **kwargs)
    assert slot is not None
    return slot


def _raw_pool(settings: Any) -> dict:
    return json.loads(infra_pool.path_of(settings).read_text(encoding="utf-8"))


# --------------------------------------------------------------- файл и путь


def test_pool_lives_next_to_product_secrets(tmp_path):
    settings = _settings(tmp_path)
    assert infra_pool.path_of(settings) == tmp_path / "infra" / "pool.json"
    assert infra_pool.lock_path(settings) == tmp_path / "infra" / "pool.lock"


def test_missing_pool_file_is_an_empty_pool(tmp_path):
    stats = infra_pool.stats(_settings(tmp_path))
    assert stats == {"total": 0, "free": 0, "leased": 0, "kinds": {}}


def test_broken_pool_file_is_an_empty_pool(tmp_path):
    settings = _settings(tmp_path)
    path = infra_pool.path_of(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{это не json", encoding="utf-8")
    assert infra_pool.stats(settings)["total"] == 0
    assert infra_pool.take(settings, "proj") is None


def test_garbage_slots_are_skipped_not_fatal(tmp_path):
    settings = _settings(tmp_path)
    path = infra_pool.path_of(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "slots": [
                    "строка",
                    {"slot_id": "плохой id"},
                    {"slot_id": "ok-1", "db_url": DB},
                ],
            }
        ),
        encoding="utf-8",
    )
    items = infra_pool.slots(settings)
    assert [slot.slot_id for slot in items] == ["ok-1"]


# --------------------------------------------------------------- добавление


def test_add_stores_slot_in_private_file(tmp_path):
    settings = _settings(tmp_path)
    slot = _add(settings)
    path = infra_pool.path_of(settings)
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = _raw_pool(settings)
    assert data["version"] == 1
    assert data["slots"][0]["slot_id"] == slot.slot_id
    assert data["slots"][0]["db_url"] == DB


def test_add_refuses_slot_without_any_access(tmp_path):
    settings = _settings(tmp_path)
    assert infra_pool.add(settings, project_ref="ref-empty") is None
    assert infra_pool.stats(settings)["total"] == 0


def test_add_dedups_by_project_ref(tmp_path):
    settings = _settings(tmp_path)
    first = _add(settings, project_ref="ref-1")
    second = _add(settings, db_url="postgresql://other", project_ref="ref-1")
    assert first.slot_id == second.slot_id
    assert infra_pool.stats(settings)["total"] == 1


def test_add_dedups_by_connection_string(tmp_path):
    settings = _settings(tmp_path)
    first = _add(settings, project_ref="ref-1")
    second = _add(settings, project_ref="ref-2")
    assert first.slot_id == second.slot_id
    assert infra_pool.stats(settings)["total"] == 1


def test_add_invents_its_own_slot_id(tmp_path):
    settings = _settings(tmp_path)
    slot = _add(settings)
    assert slot.slot_id.startswith("slot-")
    assert slot.slot_id.isascii()


def test_add_keeps_explicit_slot_id(tmp_path):
    settings = _settings(tmp_path)
    slot = _add(settings, slot_id="own-slot-1")
    assert slot.slot_id == "own-slot-1"


def test_add_replaces_busy_slot_id(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1", db_url=DB, slot_id="same")
    second = _add(
        settings, project_ref="ref-2", db_url="postgresql://other", slot_id="same"
    )
    assert second.slot_id != "same"


def test_add_respects_pool_ceiling(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(infra_pool, "MAX_SLOTS", 1)
    _add(settings, project_ref="ref-1")
    assert infra_pool.add(settings, db_url="postgresql://other", project_ref="ref-2") is None
    assert infra_pool.stats(settings)["total"] == 1


# ------------------------------------------------------------ наружу без тайн


def test_public_view_has_no_secrets(tmp_path):
    slot = _add(_settings(tmp_path), service_key=SERVICE, note="запас")
    public = slot.public()
    text = json.dumps(public, ensure_ascii=False)
    assert DB not in text
    assert ANON not in text
    assert SERVICE not in text
    assert public["env"] == [
        "DATABASE_URL",
        "SUPABASE_ANON_KEY",
        "SUPABASE_SERVICE_KEY",
        "SUPABASE_URL",
    ]
    assert public["note"] == "запас"


def test_record_for_file_keeps_secrets(tmp_path):
    slot = _add(_settings(tmp_path), service_key=SERVICE)
    record = slot.as_record()
    assert record["db_url"] == DB
    assert record["anon_key"] == ANON
    assert record["service_key"] == SERVICE


def test_env_vars_are_what_product_reads(tmp_path):
    slot = _add(_settings(tmp_path), service_key=SERVICE)
    assert slot.env_vars() == {
        "DATABASE_URL": DB,
        "SUPABASE_URL": API,
        "SUPABASE_ANON_KEY": ANON,
        "SUPABASE_SERVICE_KEY": SERVICE,
    }


def test_stats_count_free_and_leased(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1", db_url=DB)
    _add(settings, project_ref="ref-2", db_url="postgresql://second")
    infra_pool.take(settings, "proj-1")
    stats = infra_pool.stats(settings)
    assert stats["total"] == 2
    assert stats["free"] == 1
    assert stats["leased"] == 1
    assert stats["kinds"] == {"supabase": 2}


def test_status_tells_pool_is_ready(tmp_path):
    settings = _settings(tmp_path)
    empty = infra_pool.status(settings)
    assert empty["enabled"] is False
    _add(settings)
    ready = infra_pool.status(settings)
    assert ready["enabled"] is True
    assert ready["free"] == 1
    assert ready["path"] == str(tmp_path / "infra" / "pool.json")


def test_slot_without_access_is_not_counted_as_free(tmp_path):
    settings = _settings(tmp_path)
    path = infra_pool.path_of(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "slots": [{"slot_id": "empty-1", "project_ref": "r"}]}),
        encoding="utf-8",
    )
    assert infra_pool.stats(settings)["free"] == 0
    assert infra_pool.take(settings, "proj") is None


# ------------------------------------------------------------------- выдача


def test_take_leases_the_free_slot(tmp_path):
    settings = _settings(tmp_path)
    slot = _add(settings)
    taken = infra_pool.take(settings, "proj-1")
    assert taken is not None
    assert taken.slot_id == slot.slot_id
    assert taken.leased_by == "proj-1"
    assert taken.leased_at
    assert infra_pool.stats(settings)["free"] == 0


def test_take_is_idempotent_for_the_same_project(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1")
    _add(settings, project_ref="ref-2", db_url="postgresql://second")
    first = infra_pool.take(settings, "proj-1")
    again = infra_pool.take(settings, "proj-1")
    assert first is not None and again is not None
    assert first.slot_id == again.slot_id
    assert infra_pool.stats(settings)["leased"] == 1
    assert infra_pool.stats(settings)["free"] == 1


def test_take_gives_different_slots_to_different_projects(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1")
    _add(settings, project_ref="ref-2", db_url="postgresql://second")
    one = infra_pool.take(settings, "proj-1")
    two = infra_pool.take(settings, "proj-2")
    assert one is not None and two is not None
    assert one.slot_id != two.slot_id


def test_take_returns_none_when_pool_is_empty(tmp_path):
    assert infra_pool.take(_settings(tmp_path), "proj-1") is None


def test_take_returns_none_when_all_slots_are_leased(tmp_path):
    settings = _settings(tmp_path)
    _add(settings)
    assert infra_pool.take(settings, "proj-1") is not None
    assert infra_pool.take(settings, "proj-2") is None


def test_take_needs_a_project_id(tmp_path):
    settings = _settings(tmp_path)
    _add(settings)
    assert infra_pool.take(settings, "") is None
    assert infra_pool.stats(settings)["free"] == 1


def test_take_filters_by_kind(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1", kind="render")
    assert infra_pool.take(settings, "proj-1", kind="supabase") is None
    taken = infra_pool.take(settings, "proj-1", kind="render")
    assert taken is not None and taken.kind == "render"


def test_take_survives_unwritable_lock(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _add(settings)
    monkeypatch.setattr(infra_pool, "lock_path", lambda _s: tmp_path)
    taken = infra_pool.take(settings, "proj-1")
    assert taken is not None
    assert taken.leased_by == "proj-1"


def test_concurrent_take_does_not_hand_out_one_slot_twice(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1")
    _add(settings, project_ref="ref-2", db_url="postgresql://second")
    results: list[Slot | None] = []
    lock = threading.Lock()

    def worker(project: str) -> None:
        slot = infra_pool.take(settings, project)
        with lock:
            results.append(slot)

    threads = [threading.Thread(target=worker, args=(f"proj-{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    taken = [slot for slot in results if slot is not None]
    assert len(taken) == 2
    assert len({slot.slot_id for slot in taken}) == 2
    assert len({slot.leased_by for slot in taken}) == 2


# ----------------------------------------------------------------- возврат


def test_release_returns_slot_to_the_pool(tmp_path):
    settings = _settings(tmp_path)
    _add(settings)
    infra_pool.take(settings, "proj-1")
    freed = infra_pool.release(settings, "proj-1")
    assert freed is not None
    assert freed.leased_by == ""
    assert freed.leased_at == ""
    assert infra_pool.stats(settings)["free"] == 1
    assert infra_pool.take(settings, "proj-2") is not None


def test_release_of_unknown_project_is_none(tmp_path):
    settings = _settings(tmp_path)
    _add(settings)
    infra_pool.take(settings, "proj-1")
    assert infra_pool.release(settings, "proj-2") is None
    assert infra_pool.stats(settings)["leased"] == 1


def test_release_needs_a_project_id(tmp_path):
    settings = _settings(tmp_path)
    _add(settings)
    infra_pool.take(settings, "proj-1")
    assert infra_pool.release(settings, "") is None


# --------------------------------------------------------------------- seed


def test_seed_without_tokens_names_the_missing_vars(tmp_path):
    result = infra_pool.seed(_settings(tmp_path), 2)
    assert result["ok"] is False
    assert result["added"] == []
    assert "FACTORY_SUPABASE_ACCESS_TOKEN" in result["detail"]
    assert "FACTORY_SUPABASE_ORG_ID" in result["detail"]


def test_seed_with_zero_count_creates_nothing(tmp_path):
    result = infra_pool.seed(_with_keys(tmp_path), 0)
    assert result["ok"] is False
    assert result["added"] == []


def _fake_provision(settings: Any, project_id: str, **kwargs: Any) -> InfraResult:
    """Двойник Supabase: слот с уникальными доступом и ссылкой на проект."""
    return InfraResult(
        ok=True,
        status="created",
        project_ref=f"ref-{project_id}",
        api_url=f"https://{project_id}.supabase.co",
        db_url=f"postgresql://u:p@db.{project_id}.test:5432/postgres",
        anon_key=f"anon-{project_id}",
        detail=f"проект {project_id}",
    )


def test_seed_fills_pool_from_provider(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    monkeypatch.setattr(infra_provision, "provision", _fake_provision)
    result = infra_pool.seed(settings, 2)
    assert result["ok"] is True
    assert len(result["added"]) == 2
    assert infra_pool.stats(settings)["free"] == 2
    text = json.dumps(result, ensure_ascii=False)
    assert "postgresql://" not in text
    assert "anon-pool" not in text


def test_seed_is_idempotent(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    monkeypatch.setattr(infra_provision, "provision", _fake_provision)
    infra_pool.seed(settings, 2)
    again = infra_pool.seed(settings, 2)
    assert again["ok"] is True
    assert infra_pool.stats(settings)["total"] == 2


def test_seed_stops_on_provider_refusal(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)

    def refuse(*args: Any, **kwargs: Any) -> InfraResult:
        return InfraResult(ok=False, status="refused", detail="402 payment required")

    monkeypatch.setattr(infra_provision, "provision", refuse)
    result = infra_pool.seed(settings, 2)
    assert result["ok"] is False
    assert result["added"] == []
    assert "402" in result["detail"]
    assert infra_pool.stats(settings)["total"] == 0


def test_seed_survives_provider_exception(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)

    def boom(*args: Any, **kwargs: Any) -> InfraResult:
        raise RuntimeError("сеть недоступна")

    monkeypatch.setattr(infra_provision, "provision", boom)
    result = infra_pool.seed(settings, 1)
    assert result["ok"] is False
    assert "RuntimeError" in result["detail"]


# ------------------------------------------- быстрый старт получает доступ


def test_ensure_takes_pool_slot_without_owner_tokens(tmp_path):
    settings = _settings(tmp_path)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    _add(settings, service_key=SERVICE)

    result = ensure(settings, project_dir, "proj")

    assert result.ok is True
    assert result.status == "pool"
    assert result.db_url == DB
    assert result.env_vars()["DATABASE_URL"] == DB
    assert infra_pool.stats(settings)["leased"] == 1
    record = infra_provision.read_record(project_dir)
    assert record["status"] == "pool"
    assert record["slot_id"]
    assert infra_provision.stored_env(settings, "proj")["DATABASE_URL"] == DB


def test_ensure_pool_slot_is_reused_on_second_call(tmp_path):
    settings = _settings(tmp_path)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    _add(settings, project_ref="ref-1")
    _add(settings, project_ref="ref-2", db_url="postgresql://second")

    ensure(settings, project_dir, "proj")
    again = ensure(settings, project_dir, "proj")

    assert again.ok is True
    assert again.status == "ready"
    assert infra_pool.stats(settings)["leased"] == 1
    assert infra_pool.stats(settings)["free"] == 1


def test_ensure_without_tokens_and_empty_pool_still_refuses(tmp_path):
    settings = _settings(tmp_path)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    result = ensure(settings, project_dir, "proj")

    assert result.ok is False
    assert result.status == "refused"
    assert "FACTORY_SUPABASE_ACCESS_TOKEN" in result.detail
    assert not infra_provision.read_record(project_dir)


def test_ensure_prefers_own_tokens_over_the_pool(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    _add(settings)
    monkeypatch.setattr(infra_provision, "provision", _fake_provision)

    result = ensure(settings, project_dir, "proj")

    assert result.ok is True
    assert result.status == "created"
    assert infra_pool.stats(settings)["free"] == 1


def test_ensure_falls_back_to_pool_when_provider_refused(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    _add(settings)

    def refuse(*args: Any, **kwargs: Any) -> InfraResult:
        return InfraResult(ok=False, status="refused", detail="402 payment required")

    monkeypatch.setattr(infra_provision, "provision", refuse)

    result = ensure(settings, project_dir, "proj")

    assert result.ok is True
    assert result.status == "pool"
    assert infra_pool.stats(settings)["leased"] == 1


def test_pool_line_is_secret_free(tmp_path):
    settings = _settings(tmp_path)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    _add(settings, service_key=SERVICE)
    line = ensure(settings, project_dir, "proj").as_line()
    assert "слот пула" in line
    assert DB not in line
    assert ANON not in line
    assert SERVICE not in line


# ----------------------------------------------- пул виден владельцу и API


def test_config_exposes_infra_pool_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache, get_settings

    clear_settings_cache()
    try:
        infra_pool.add(get_settings(), db_url=DB, api_url=API, anon_key=ANON)
        from fastapi.testclient import TestClient

        from factory.web.app import app

        with TestClient(app) as tc:
            body = tc.get("/api/config").json()
        assert body["infra_pool"]["total"] == 1
        assert body["infra_pool"]["free"] == 1
        assert body["infra_pool"]["enabled"] is True
        text = json.dumps(body, ensure_ascii=False)
        assert DB not in text
        assert ANON not in text
    finally:
        clear_settings_cache()


def test_config_pool_is_off_when_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        from fastapi.testclient import TestClient

        from factory.web.app import app

        with TestClient(app) as tc:
            body = tc.get("/api/config").json()
        assert body["infra_pool"]["free"] == 0
        assert body["infra_pool"]["enabled"] is False
    finally:
        clear_settings_cache()


def test_spa_shows_infra_pool_line():
    html = Path("src/factory/web/static/index.html").read_text(encoding="utf-8")
    assert '"Infra pool"' in html
    assert "c.infra_pool" in html


# ------------------------------------------------------------------- CLI


def test_cli_pool_status_reports_empty_pool(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        result = CliRunner().invoke(cli_app, ["infra", "pool", "status"])
    finally:
        clear_settings_cache()
    assert result.exit_code == 0
    assert "Свободных слотов нет" in result.stdout


def test_cli_pool_add_then_status_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    runner = CliRunner()
    clear_settings_cache()
    try:
        added = runner.invoke(
            cli_app,
            ["infra", "pool", "add", "--db-url", DB, "--api-url", API, "--ref", "ref-1"],
        )
        assert added.exit_code == 0
        view = runner.invoke(cli_app, ["infra", "pool", "status", "--json"])
    finally:
        clear_settings_cache()
    assert view.exit_code == 0
    assert '"free": 1' in view.stdout
    assert DB not in view.stdout


def test_cli_pool_add_without_access_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        result = CliRunner().invoke(cli_app, ["infra", "pool", "add", "--note", "пусто"])
    finally:
        clear_settings_cache()
    assert result.exit_code == 1


def test_cli_pool_seed_without_tokens_is_honest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        result = CliRunner().invoke(cli_app, ["infra", "pool", "seed", "--count", "2"])
    finally:
        clear_settings_cache()
    assert "FACTORY_SUPABASE_ACCESS_TOKEN" in result.stdout


def test_cli_pool_release_unknown_project_is_quiet(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        result = CliRunner().invoke(
            cli_app, ["infra", "pool", "release", "--project", "proj-1"]
        )
    finally:
        clear_settings_cache()
    assert result.exit_code == 0
    assert "слота нет" in result.stdout
