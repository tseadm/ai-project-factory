

from pathlib import Path


class TestTenantIsolation:
    """Фаза 5: изоляция хранилищ по тенантам."""

    def test_no_tenant_keeps_global_paths(self):
        from factory.config import Settings

        s = Settings(tenant_id="")
        assert s.workdir_root == Path("data/projects")
        assert s.gates_dir == Path("data/gates")
        assert s.checkpoint_db_path == Path("data/checkpoints.sqlite3")

    def test_tenant_moves_paths_under_tenant_dir(self):
        from factory.config import Settings

        s = Settings(tenant_id="acme")
        assert s.workdir_root == Path("data/tenants/acme/projects")
        assert s.gates_dir == Path("data/tenants/acme/gates")
        assert s.checkpoint_db_path == Path("data/tenants/acme/checkpoints.sqlite3")

    def test_tenant_slug_normalized(self):
        from factory.config import Settings

        s = Settings(tenant_id="  ACME-01  ")
        assert s.tenant_id == "acme-01"
        assert s.workdir_root == Path("data/tenants/acme-01/projects")

    def test_invalid_tenant_rejected(self):
        import pytest

        from factory.config import Settings

        for bad in ["../etc", "acme/../x", "a b", "acme!", "x" * 65]:
            with pytest.raises(ValueError, match="FACTORY_TENANT_ID"):
                Settings(tenant_id=bad)

    def test_tenants_do_not_share_storage(self):
        from factory.config import Settings

        a = Settings(tenant_id="alpha")
        b = Settings(tenant_id="beta")
        assert a.workdir_root != b.workdir_root
        assert a.gates_dir != b.gates_dir
        assert a.checkpoint_db_path != b.checkpoint_db_path

    def test_isolation_idempotent(self):
        """Повторная валидация не должна добавлять префикс дважды."""
        from factory.config import Settings

        s = Settings(tenant_id="acme")
        s2 = Settings(tenant_id="acme", workdir_root=s.workdir_root)
        assert s2.workdir_root == Path("data/tenants/acme/projects")


class TestTenantSettingsCache:
    """get_tenant_settings: отдельные настройки на тенанта, кэш по slug."""

    def test_empty_tenant_returns_global(self):
        from factory.config import clear_settings_cache, get_settings, get_tenant_settings

        clear_settings_cache()
        assert get_tenant_settings("") is get_settings()

    def test_tenant_settings_isolated(self):
        from factory.config import clear_settings_cache, get_tenant_settings

        clear_settings_cache()
        a = get_tenant_settings("alpha")
        b = get_tenant_settings("beta")
        assert a.workdir_root != b.workdir_root
        assert a.tenant_id == "alpha"
        assert b.tenant_id == "beta"

    def test_tenant_settings_cached(self):
        from factory.config import clear_settings_cache, get_tenant_settings

        clear_settings_cache()
        assert get_tenant_settings("acme") is get_tenant_settings("acme")

    def test_clear_cache_resets(self):
        from factory.config import clear_settings_cache, get_tenant_settings

        clear_settings_cache()
        first = get_tenant_settings("acme")
        clear_settings_cache()
        second = get_tenant_settings("acme")
        assert first is not second
        assert first.workdir_root == second.workdir_root

    def test_create_factory_graph_with_tenant(self):
        from factory.config import clear_settings_cache
        from factory.graph.builder import create_factory_graph

        clear_settings_cache()
        g = create_factory_graph("acme")
        assert g.settings.tenant_id == "acme"
        assert "tenants/acme" in str(g.settings.workdir_root)

    def test_create_factory_graph_without_tenant(self):
        from factory.config import clear_settings_cache
        from factory.graph.builder import create_factory_graph

        clear_settings_cache()
        g = create_factory_graph()
        assert g.settings.tenant_id == ""
