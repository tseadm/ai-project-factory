"""L89: пул инфраструктуры обслуживает себя сам — zero-config по умолчанию.

До L89 «всё включено» требовало ручной команды `factory infra pool seed`:
пока владелец её не выполнит, пул был пуст, и продукт-приложение оставался
на SQLite. Здесь проверяется, что пул держит себя налитым сам:

* автопул включён по умолчанию (`FACTORY_INFRA_POOL_AUTO`, цель —
  `FACTORY_INFRA_POOL_SIZE` = 4 свободных слота);
* `auto_refill` досоздаёт слоты до цели, не переиспользуя занятые имена
  `pool-N`, и молчит без сети, когда токенов провайдера нет;
* `reclaim` возвращает в пул слоты продуктов, которых больше нет;
* `ensure` без токенов владельца сам наполняет пул и выдаёт слот продукту;
* отказы честные: выключенный флаг, пустой провайдер и отказ провайдера
  видны словами, а не «всё ок».
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from factory.services import infra_pool, infra_provision
from factory.services.infra_provision import InfraResult, ensure

DB = "postgresql://u:p@db.example.test:5432/postgres"
API = "https://ref.supabase.co"
ANON = "anon-key-value"


# ------------------------------------------------------------------ helpers


def _settings(tmp_path: Path, **over: Any) -> SimpleNamespace:
    """Настройки пула: свой каталог секретов, корень продуктов и никаких токенов.

    `workdir_root` здесь есть намеренно: `reclaim` без него консервативен и
    ничего не возвращает (проверить живость продукта нечем).
    """
    base: dict[str, Any] = {
        "infra_path": tmp_path / "infra",
        "workdir_root": tmp_path / "projects",
        "supabase_access_token": "",
        "supabase_org_id": "",
        "supabase_region": "eu-central-1",
        "supabase_db_pass": "",
    }
    base.update(over)
    return SimpleNamespace(**base)


def _with_keys(tmp_path: Path, **over: Any) -> SimpleNamespace:
    """Настройки с токенами Supabase: провайдер доступен фабрике."""
    return _settings(
        tmp_path,
        supabase_access_token="sbp_tok",
        supabase_org_id="org-1",
        **over,
    )


def _add(settings: Any, **over: Any) -> infra_pool.Slot:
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


def _fake_provision(settings: Any, project_id: str, **kwargs: Any) -> InfraResult:
    """Двойник Supabase: у каждого проекта свой доступ и свой ref."""
    return InfraResult(
        ok=True,
        status="created",
        project_ref=f"ref-{project_id}",
        api_url=f"https://{project_id}.supabase.co",
        db_url=f"postgresql://u:p@db.{project_id}.test:5432/postgres",
        anon_key=f"anon-{project_id}",
        detail=f"проект {project_id}",
    )


# ------------------------------------------------------------ настройки L89


def test_auto_pool_is_on_by_default(tmp_path):
    """Zero-config: без флага автопул включён."""
    assert infra_pool.auto_enabled(_settings(tmp_path)) is True
    assert infra_pool.target_size(_settings(tmp_path)) == 4


def test_auto_pool_can_be_switched_off(tmp_path):
    settings = _settings(tmp_path, infra_pool_auto=False)
    assert infra_pool.auto_enabled(settings) is False


@pytest.mark.parametrize(
    ("raw", "want"),
    [(0, 0), (1, 1), (4, 4), (200, 200), (300, 200), (-5, 0), ("7", 7), ("мусор", 4), (None, 4)],
)
def test_target_size_is_clamped_and_survives_garbage(tmp_path, raw, want):
    settings = _settings(tmp_path, infra_pool_size=raw)
    assert infra_pool.target_size(settings) == want


def test_need_counts_only_missing_free_slots(tmp_path):
    settings = _settings(tmp_path)
    assert infra_pool.need(settings) == 4
    _add(settings, project_ref="ref-1")
    _add(settings, project_ref="ref-2", db_url="postgresql://second")
    assert infra_pool.need(settings) == 2
    # занятый слот не считается свободным: свободных осталось одно, нужно три
    infra_pool.take(settings, "proj-1")
    assert infra_pool.stats(settings)["free"] == 1
    assert infra_pool.need(settings) == 3


def test_need_is_zero_when_pool_is_full(tmp_path):
    settings = _settings(tmp_path, infra_pool_size=2)
    _add(settings, project_ref="ref-1")
    _add(settings, project_ref="ref-2", db_url="postgresql://second")
    assert infra_pool.need(settings) == 0


def test_status_tells_auto_target_and_refillability(tmp_path):
    empty = infra_pool.status(_settings(tmp_path))
    assert empty["auto"] is True
    assert empty["target"] == 4
    assert empty["need"] == 4
    assert empty["refillable"] is False  # токенов провайдера нет

    with_keys = infra_pool.status(_with_keys(tmp_path))
    assert with_keys["refillable"] is True


def test_status_with_disabled_auto_is_not_refillable(tmp_path):
    view = infra_pool.status(_with_keys(tmp_path, infra_pool_auto=False))
    assert view["auto"] is False
    assert view["refillable"] is False


# ------------------------------------------------------------- ручная дозаправка


def test_seed_start_numbers_new_slots_after_the_busy_ones(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    monkeypatch.setattr(infra_provision, "provision", _fake_provision)
    infra_pool.seed(settings, 2)
    assert infra_pool.next_index(settings) == 2

    infra_pool.seed(settings, 2, start=infra_pool.next_index(settings) + 1)

    assert infra_pool.next_index(settings) == 4
    assert infra_pool.stats(settings)["total"] == 4
    assert infra_pool.stats(settings)["free"] == 4


def test_next_index_without_slots_is_zero(tmp_path):
    assert infra_pool.next_index(_settings(tmp_path)) == 0


# --------------------------------------------------------------- auto_refill


def test_auto_refill_without_tokens_is_skipped_without_network(tmp_path, monkeypatch):
    def boom(*args: Any, **kwargs: Any) -> InfraResult:
        raise AssertionError("в сеть без токенов ходить нельзя")

    monkeypatch.setattr(infra_provision, "provision", boom)
    result = infra_pool.auto_refill(_settings(tmp_path))

    assert result["ok"] is False
    assert result["skipped"] is True
    assert result["added"] == []
    assert "FACTORY_SUPABASE_ACCESS_TOKEN" in result["detail"]
    assert "FACTORY_SUPABASE_ORG_ID" in result["detail"]


def test_auto_refill_is_off_when_the_flag_is_off(tmp_path, monkeypatch):
    def boom(*args: Any, **kwargs: Any) -> InfraResult:
        raise AssertionError("автопул выключен — в сеть нельзя")

    monkeypatch.setattr(infra_provision, "provision", boom)
    result = infra_pool.auto_refill(_with_keys(tmp_path, infra_pool_auto=False))

    assert result["skipped"] is True
    assert "FACTORY_INFRA_POOL_AUTO" in result["detail"]


def test_auto_refill_does_nothing_when_pool_is_full(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path, infra_pool_size=2)

    def boom(*args: Any, **kwargs: Any) -> InfraResult:
        raise AssertionError("пул полон — в сеть нельзя")

    monkeypatch.setattr(infra_provision, "provision", boom)
    _add(settings, project_ref="ref-1")
    _add(settings, project_ref="ref-2", db_url="postgresql://second")

    result = infra_pool.auto_refill(settings)

    assert result["ok"] is True
    assert result["skipped"] is True
    assert "пул полон" in result["detail"]


def test_auto_refill_fills_the_pool_up_to_the_target(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    monkeypatch.setattr(infra_provision, "provision", _fake_provision)

    result = infra_pool.auto_refill(settings)

    assert result["ok"] is True
    assert result["skipped"] is False
    assert result["grew"] == 4
    assert infra_pool.stats(settings)["free"] == 4
    text = json.dumps(result, ensure_ascii=False)
    assert "postgresql://" not in text
    assert "anon-pool" not in text


def test_auto_refill_tops_up_only_what_is_missing(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    monkeypatch.setattr(infra_provision, "provision", _fake_provision)
    infra_pool.seed(settings, 1)
    infra_pool.take(settings, "proj-1")  # один слот занят

    result = infra_pool.auto_refill(settings)

    # цель — четыре свободных; занятый слот не считается, поэтому досоздаются
    # четыре новых, а не три
    assert result["ok"] is True
    assert result["grew"] == 4
    stats = infra_pool.stats(settings)
    assert stats["total"] == 5
    assert stats["free"] == 4
    assert stats["leased"] == 1
    assert infra_pool.next_index(settings) == 5


def test_auto_refill_is_honest_when_provider_refuses(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)

    def refuse(*args: Any, **kwargs: Any) -> InfraResult:
        return InfraResult(ok=False, status="refused", detail="402 payment required")

    monkeypatch.setattr(infra_provision, "provision", refuse)

    result = infra_pool.auto_refill(settings)

    assert result["ok"] is False
    assert result["skipped"] is False
    assert result["added"] == []
    assert "402" in result["detail"]
    assert infra_pool.stats(settings)["total"] == 0


def test_auto_refill_does_not_loop_when_provider_refuses(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    calls: list[str] = []

    def refuse(settings: Any, project_id: str, **kwargs: Any) -> InfraResult:
        calls.append(project_id)
        return InfraResult(ok=False, status="refused", detail="нет квоты")

    monkeypatch.setattr(infra_provision, "provision", refuse)

    infra_pool.auto_refill(settings)

    assert calls == ["pool-1"]


# ------------------------------------------------------------------- reclaim


def test_reclaim_returns_the_slot_of_a_gone_product(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1")
    infra_pool.take(settings, "dead-project")

    result = infra_pool.reclaim(settings)

    assert result["freed"]
    assert infra_pool.stats(settings)["leased"] == 0
    assert infra_pool.stats(settings)["free"] == 1


def test_reclaim_keeps_the_slot_of_a_living_product(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1")
    infra_pool.take(settings, "alive-project")
    projects = tmp_path / "projects"
    (projects / "alive-project").mkdir(parents=True)

    result = infra_pool.reclaim(settings)

    assert result["freed"] == []
    assert infra_pool.stats(settings)["leased"] == 1


def test_reclaim_keeps_the_slot_whose_secrets_are_on_disk(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1")
    infra_pool.take(settings, "moved-project")
    secrets_file = infra_pool.path_of(settings).with_name("moved-project.json")
    secrets_file.write_text("{}", encoding="utf-8")

    result = infra_pool.reclaim(settings)

    assert result["freed"] == []
    assert infra_pool.stats(settings)["leased"] == 1


def test_reclaim_is_conservative_without_a_projects_root(tmp_path):
    settings = _settings(tmp_path)
    del settings.workdir_root
    _add(settings, project_ref="ref-1")
    infra_pool.take(settings, "unknown-project")

    result = infra_pool.reclaim(settings)

    assert result["freed"] == []
    assert infra_pool.stats(settings)["leased"] == 1


def test_reclaim_of_an_empty_pool_is_quiet(tmp_path):
    result = infra_pool.reclaim(_settings(tmp_path))
    assert result["freed"] == []
    assert result["ok"] is True


def test_reclaim_does_not_touch_a_free_slot(tmp_path):
    settings = _settings(tmp_path)
    _add(settings, project_ref="ref-1")
    result = infra_pool.reclaim(settings)
    assert result["freed"] == []
    assert infra_pool.stats(settings)["free"] == 1


# ----------------------------------------------------------------- auto_step


def test_auto_step_returns_slots_and_refills_in_one_go(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path, infra_pool_size=2)
    monkeypatch.setattr(infra_provision, "provision", _fake_provision)
    _add(settings, project_ref="ref-1")
    infra_pool.take(settings, "dead-project")

    result = infra_pool.auto_step(settings)

    assert result["ok"] is True
    assert result["freed"]
    assert result["added"]
    stats = infra_pool.stats(settings)
    assert stats["leased"] == 0
    assert stats["free"] == 2


def test_auto_step_without_tokens_is_quiet_and_honest(tmp_path):
    result = infra_pool.auto_step(_settings(tmp_path))
    assert result["freed"] == []
    assert result["added"] == []
    assert "нужны FACTORY_SUPABASE_ACCESS_TOKEN" in result["detail"]


# --------------------------------------------- ensure сам наполняет пул (L89)


def _provider_refuses_products(settings: Any, project_id: str, **kwargs: Any) -> InfraResult:
    """Продуктовый проект провайдер не даёт, а слоты пула — да."""
    if project_id.startswith("pool-"):
        return _fake_provision(settings, project_id, **kwargs)
    return InfraResult(ok=False, status="refused", detail="402 payment required")


def test_ensure_refills_an_empty_pool_and_hands_out_a_slot(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    monkeypatch.setattr(infra_provision, "provision", _provider_refuses_products)

    result = ensure(settings, project_dir, "proj")

    assert result.ok is True
    assert result.status == "pool"
    assert result.env_vars()["DATABASE_URL"]
    stats = infra_pool.stats(settings)
    assert stats["leased"] == 1
    assert stats["total"] == 4  # пул наполнен до цели, а не одним слотом


def test_ensure_does_not_refill_when_auto_pool_is_off(tmp_path, monkeypatch):
    settings = _with_keys(tmp_path, infra_pool_auto=False)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    monkeypatch.setattr(infra_provision, "provision", _provider_refuses_products)

    result = ensure(settings, project_dir, "proj")

    assert result.ok is False
    assert result.status == "refused"
    assert infra_pool.stats(settings)["total"] == 0


def test_ensure_without_tokens_never_refills_the_pool(tmp_path):
    settings = _settings(tmp_path)  # токенов нет: провайдер отказывает сам, без сети
    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    result = ensure(settings, project_dir, "proj")

    assert result.ok is False
    assert result.status == "refused"
    assert "FACTORY_SUPABASE_ACCESS_TOKEN" in result.detail
    assert infra_pool.stats(settings)["total"] == 0


def test_ensure_reclaims_a_dead_slot_before_asking_the_provider(tmp_path, monkeypatch):
    settings = _settings(tmp_path)  # токенов нет: слот должен прийти из пула
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    _add(settings, project_ref="ref-1")
    infra_pool.take(settings, "dead-project")

    result = ensure(settings, project_dir, "proj")

    assert result.ok is True
    assert result.status == "pool"
    stats = infra_pool.stats(settings)
    assert stats["leased"] == 1
    assert stats["free"] == 0


# --------------------------------------------------------- пул виден снаружи


def test_config_exposes_auto_pool_fields(tmp_path, monkeypatch):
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
        pool = body["infra_pool"]
        assert pool["auto"] is True
        assert pool["target"] == 4
        assert pool["need"] == 4
        assert pool["refillable"] is False
    finally:
        clear_settings_cache()


def test_spa_shows_the_auto_pool_state():
    html = Path("src/factory/web/static/index.html").read_text(encoding="utf-8")
    assert "c.infra_pool.auto" in html
    assert "c.infra_pool.target" in html


# ------------------------------------------------------------------- CLI


def test_cli_pool_status_shows_the_target_and_auto(tmp_path, monkeypatch):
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
    assert "цель 4" in result.stdout
    assert "автопул вкл" in result.stdout


def test_cli_pool_auto_without_tokens_is_honest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        result = CliRunner().invoke(cli_app, ["infra", "pool", "auto"])
    finally:
        clear_settings_cache()
    assert result.exit_code == 0
    assert "FACTORY_SUPABASE_ACCESS_TOKEN" in result.stdout


def test_cli_pool_auto_json_reports_freed_and_added(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_INFRA_POOL_SIZE", "1")
    monkeypatch.chdir(tmp_path)
    from typer.testing import CliRunner

    from factory.cli import app as cli_app
    from factory.config import clear_settings_cache

    clear_settings_cache()
    try:
        result = CliRunner().invoke(cli_app, ["infra", "pool", "auto", "--json"])
    finally:
        clear_settings_cache()
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["freed"] == []
    assert payload["added"] == []
