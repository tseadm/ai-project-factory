"""L65: реферальная петля — приглашение, релиз приглашённого, бесплатный забег.

L63 дал аккаунты и кредиты, но привести нового владельца можно было только
руками. Здесь проверяется петля целиком: у владельца есть код и ссылка
`/login?ref=<код>`, приглашённый входит по ней и заводит свой аккаунт, а
бесплатный забег пригласивший получает не за регистрацию, а за то, что
приглашённый **дошёл до релиза** (и ровно один раз). Плюс счётчик K —
`релизов на владельца × показов на релиз × конверсия показа в новый забег`.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.services import accounts, referrals

OWNER = "owner@example.com"
FRIEND = "friend@example.com"
OTHER = "other@example.com"
GOOD = "kate@example.com"
LIVE = "https://coffee.example.com"


def _store(tmp_path, **kwargs):
    return referrals.ReferralStore(tmp_path / "data" / "referrals.json", **kwargs)


def _owner_code(store, email: str = OWNER) -> str:
    slug = accounts.slug_of(email)
    code = store.code_for(slug)
    assert code
    return code


def _invite(store, code, email: str = FRIEND):
    invite = store.register(code, accounts.slug_of(email))
    assert invite is not None
    return invite


# ------------------------------------------------------------- код и ссылка


def test_code_is_deterministic_and_short():
    first = referrals.code_of("kate-5357f9")
    assert first == referrals.code_of("kate-5357f9")
    assert len(first) == referrals.CODE_LEN
    assert referrals.valid_code(first) == first


def test_different_owners_get_different_codes():
    assert referrals.code_of("kate-5357f9") != referrals.code_of("vasya-111111")


@pytest.mark.parametrize("bad", ["", "   ", "не slug", "kate/1", None, "a" * 70])
def test_code_of_rejects_bad_slug(bad):
    assert referrals.code_of(bad) == ""


def test_code_of_lowercases_the_slug():
    assert referrals.code_of("Kate") == referrals.code_of("kate")


def test_valid_code_normalizes_case_and_spaces():
    assert referrals.valid_code("  ABCD12  ") == "abcd12"


@pytest.mark.parametrize("bad", ["", "ab", "a" * 25, "код12", "abc-12", "abc 12", None])
def test_valid_code_rejects_garbage(bad):
    assert referrals.valid_code(bad) == ""


def test_invite_path_is_the_login_link():
    assert referrals.invite_path("abcd123456") == "/login?ref=abcd123456"


def test_invite_path_of_bad_code_is_empty():
    assert referrals.invite_path("нет") == ""


def test_invite_url_without_base_is_just_a_path():
    assert referrals.invite_url("abcd123456") == "/login?ref=abcd123456"


def test_invite_url_strips_trailing_slash():
    url = referrals.invite_url("abcd123456", "https://factory.example.com/")
    assert url == "https://factory.example.com/login?ref=abcd123456"


def test_invite_url_of_bad_code_is_empty():
    assert referrals.invite_url("нет", "https://factory.example.com") == ""


# ------------------------------------------------------------- стор: коды


def test_code_for_records_the_owner(tmp_path):
    store = _store(tmp_path)
    code = store.code_for("kate-5357f9")
    assert store.owner_of_code(code) == "kate-5357f9"


def test_code_for_is_stable_across_calls(tmp_path):
    store = _store(tmp_path)
    assert store.code_for("kate-5357f9") == store.code_for("kate-5357f9")


def test_code_for_rejects_bad_slug(tmp_path):
    store = _store(tmp_path)
    assert store.code_for("не slug") == ""
    assert not store.path.exists()


def test_owner_of_unknown_code_is_empty(tmp_path):
    store = _store(tmp_path)
    assert store.owner_of_code("abcd123456") == ""
    assert store.owner_of_code("мусор") == ""


def test_store_survives_a_broken_file(tmp_path):
    store = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{не json", encoding="utf-8")
    assert store.all_invites() == []
    assert store.total()["invited"] == 0
    code = store.code_for("kate-5357f9")
    assert store.owner_of_code(code) == "kate-5357f9"


def test_store_survives_unwritable_path(tmp_path):
    blocker = tmp_path / "data"
    blocker.mkdir(parents=True, exist_ok=True)
    (blocker / "referrals.json").mkdir()  # каталог на месте файла -> запись не выйдет
    store = referrals.ReferralStore(blocker / "referrals.json")
    assert store.register("abcd123456", "friend-1") is None
    assert store.total()["invited"] == 0


def test_broken_rows_are_skipped(tmp_path):
    store = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(
        json.dumps({
            "codes": {"abcd123456": 42},
            "invited": {"friend-1": "мусор", "friend-2": {"by": "owner-1", "code": "abcd123456"}},
        }),
        encoding="utf-8",
    )
    assert store.owner_of_code("abcd123456") == ""
    invites = store.all_invites()
    assert len(invites) == 1
    assert invites[0].slug == "friend-2"


# ------------------------------------------------------------- приглашения


def test_register_binds_the_invited_to_the_owner(tmp_path):
    store = _store(tmp_path)
    code = _owner_code(store)
    invite = _invite(store, code)
    assert invite.slug == accounts.slug_of(FRIEND)
    assert invite.by == accounts.slug_of(OWNER)
    assert invite.code == code
    assert invite.at
    assert invite.released is False
    assert invite.rewarded is False


def test_register_needs_a_known_code(tmp_path):
    store = _store(tmp_path)
    assert store.register("abcd123456", "friend-1") is None
    assert store.all_invites() == []


def test_register_refuses_self_referral(tmp_path):
    store = _store(tmp_path)
    code = _owner_code(store)
    assert store.register(code, accounts.slug_of(OWNER)) is None


def test_register_is_idempotent(tmp_path):
    store = _store(tmp_path)
    code = _owner_code(store)
    first = _invite(store, code)
    second = store.register(code, first.slug)
    assert second is not None
    assert second.at == first.at
    assert len(store.all_invites()) == 1


def test_second_owner_cannot_steal_an_invited_account(tmp_path):
    store = _store(tmp_path)
    first_code = _owner_code(store)
    _owner_code(store, OTHER)
    other_code = store.code_for(accounts.slug_of(OTHER))
    _invite(store, first_code)
    again = store.register(other_code, accounts.slug_of(FRIEND))
    assert again is not None
    assert again.by == accounts.slug_of(OWNER)


def test_register_rejects_garbage(tmp_path):
    store = _store(tmp_path)
    code = _owner_code(store)
    assert store.register("мусор", "friend-1") is None
    assert store.register(code, "не slug") is None
    assert store.register("", "") is None


def test_invites_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(referrals, "MAX_INVITED", 2)
    store = _store(tmp_path)
    code = _owner_code(store)
    assert store.register(code, "friend-1") is not None
    assert store.register(code, "friend-2") is not None
    assert store.register(code, "friend-3") is None
    assert len(store.all_invites()) == 2


def test_invite_of_finds_the_inviter(tmp_path):
    store = _store(tmp_path)
    code = _owner_code(store)
    invite = _invite(store, code)
    found = store.invite_of(invite.slug)
    assert found is not None
    assert found.by == accounts.slug_of(OWNER)


def test_invite_of_unknown_slug_is_none(tmp_path):
    store = _store(tmp_path)
    assert store.invite_of("nobody-1") is None
    assert store.invite_of("не slug") is None


def test_invites_of_lists_only_own_invites(tmp_path):
    store = _store(tmp_path)
    _invite(store, _owner_code(store))
    _invite(store, store.code_for(accounts.slug_of(OTHER)), "third@example.com")
    assert len(store.invites_of(accounts.slug_of(OWNER))) == 1
    assert len(store.invites_of(accounts.slug_of(OTHER))) == 1


def test_invite_as_line_names_the_project(tmp_path):
    store = _store(tmp_path)
    invite = _invite(store, _owner_code(store))
    line = invite.as_line()
    assert invite.slug in line
    assert "ждём релиз" in line


# ------------------------------------------------------------- релиз и забег


def test_claim_release_returns_the_owner(tmp_path):
    store = _store(tmp_path)
    invite = _invite(store, _owner_code(store))
    owner = store.claim_release(invite.slug, "coffee-1")
    assert owner == accounts.slug_of(OWNER)


def test_claim_release_is_paid_once(tmp_path):
    store = _store(tmp_path)
    invite = _invite(store, _owner_code(store))
    assert store.claim_release(invite.slug, "coffee-1") is not None
    assert store.claim_release(invite.slug, "coffee-2") is None


def test_claim_release_records_the_project(tmp_path):
    store = _store(tmp_path)
    invite = _invite(store, _owner_code(store))
    store.claim_release(invite.slug, "coffee-1")
    found = store.invite_of(invite.slug)
    assert found is not None
    assert found.released is True
    assert found.rewarded is True
    assert found.project_id == "coffee-1"


def test_claim_release_of_unknown_slug_is_none(tmp_path):
    store = _store(tmp_path)
    assert store.claim_release("nobody-1", "coffee-1") is None
    assert store.claim_release("не slug", "coffee-1") is None


def test_claim_release_survives_unwritable_path(tmp_path):
    blocker = tmp_path / "data"
    blocker.mkdir(parents=True, exist_ok=True)
    (blocker / "referrals.json").mkdir()
    store = referrals.ReferralStore(blocker / "referrals.json")
    assert store.claim_release("friend-1", "coffee-1") is None


# ------------------------------------------------------------- сводки и K


def test_stats_counts_invited_released_and_rewarded(tmp_path):
    store = _store(tmp_path)
    code = _owner_code(store)
    first = _invite(store, code)
    _invite(store, code, OTHER)
    store.claim_release(first.slug, "coffee-1")
    stats = store.stats(accounts.slug_of(OWNER))
    assert stats.invited == 2
    assert stats.released == 1
    assert stats.rewarded == 1
    assert stats.credits == 1 * referrals.DEFAULT_REWARD


def test_stats_credits_multiply_by_reward(tmp_path):
    store = _store(tmp_path, reward=3)
    code = _owner_code(store)
    invite = _invite(store, code)
    store.claim_release(invite.slug, "coffee-1")
    assert store.stats(accounts.slug_of(OWNER)).credits == 3


def test_stats_as_dict_has_a_link(tmp_path):
    store = _store(tmp_path)
    _owner_code(store)
    payload = store.stats(accounts.slug_of(OWNER)).as_dict("https://factory.example.com")
    assert payload["code"] == referrals.code_of(accounts.slug_of(OWNER))
    assert payload["path"].startswith("/login?ref=")
    assert payload["url"].startswith("https://factory.example.com/login?ref=")
    assert payload["invited"] == 0
    assert payload["invites"] == []


def test_stats_as_line_mentions_link_and_counts(tmp_path):
    store = _store(tmp_path)
    code = _owner_code(store)
    invite = _invite(store, code)
    store.claim_release(invite.slug, "coffee-1")
    line = store.stats(accounts.slug_of(OWNER)).as_line()
    assert f"/login?ref={code}" in line
    assert "приглашено 1" in line
    assert "дошли до релиза 1" in line
    assert "забегов начислено 1" in line


def test_stats_of_unknown_slug_is_empty(tmp_path):
    store = _store(tmp_path)
    stats = store.stats("nobody-1")
    assert stats.invited == 0
    assert stats.credits == 0
    assert store.stats("не slug").slug == ""


def test_owners_are_sorted_by_invites(tmp_path):
    store = _store(tmp_path)
    owner_code = _owner_code(store)
    other_code = store.code_for(accounts.slug_of(OTHER))
    _invite(store, owner_code)
    _invite(store, other_code, "third@example.com")
    _invite(store, other_code, "fourth@example.com")
    assert store.owners() == [accounts.slug_of(OTHER), accounts.slug_of(OWNER)]


def test_total_counts_everything(tmp_path):
    store = _store(tmp_path)
    code = _owner_code(store)
    invite = _invite(store, code)
    _invite(store, code, OTHER)
    store.claim_release(invite.slug, "coffee-1")
    total = store.total()
    assert total["owners"] == 1
    assert total["invited"] == 2
    assert total["released"] == 1
    assert total["rewarded"] == 1
    assert total["credits"] == 1


def test_total_on_empty_store_is_zero(tmp_path):
    store = _store(tmp_path)
    assert store.total() == {
        "owners": 0, "invited": 0, "released": 0, "rewarded": 0, "credits": 0,
    }


def test_loop_k_multiplies_three_links():
    k = referrals.loop_k(owners=2, releases=4, views=40, invites=8)
    assert k.releases_per_owner == 2.0
    assert k.views_per_release == 10.0
    assert k.invite_conversion == 0.2
    assert k.k == 4.0
    assert k.k == pytest.approx(k.invites / k.owners)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"owners": 0, "releases": 4, "views": 40, "invites": 8},
        {"owners": 2, "releases": 0, "views": 40, "invites": 8},
        {"owners": 2, "releases": 4, "views": 0, "invites": 8},
        {"owners": 2, "releases": 4, "views": 40, "invites": 0},
    ],
)
def test_loop_k_is_zero_when_a_link_is_missing(kwargs):
    assert referrals.loop_k(**kwargs).k == 0.0


def test_loop_k_ignores_negatives():
    k = referrals.loop_k(owners=-1, releases=-4, views=-40, invites=-8)
    assert (k.owners, k.releases, k.views, k.invites) == (0, 0, 0, 0)
    assert k.k == 0.0


def test_loop_k_dict_has_components():
    payload = referrals.loop_k(owners=1, releases=2, views=10, invites=2).as_dict()
    assert payload["owners"] == 1
    assert payload["releases"] == 2
    assert payload["views"] == 10
    assert payload["invites"] == 2
    assert payload["k"] == 2.0


def test_loop_k_line_shows_the_formula():
    line = referrals.loop_k(owners=1, releases=2, views=10, invites=2).as_line()
    assert line.startswith("K = 2.00")
    assert "релизов на владельца 2.00" in line
    assert "показов на релиз 5.00" in line
    assert "конверсия показа в забег 0.20" in line


# ------------------------------------------------------------- аккаунты


def test_clean_ref_accepts_a_code():
    assert accounts.clean_ref("  ABCD123456 ") == "abcd123456"


@pytest.mark.parametrize("bad", ["", "ab", "a" * 25, "код", None, "abc-def"])
def test_clean_ref_rejects_garbage(bad):
    assert accounts.clean_ref(bad) == ""


def test_request_login_keeps_ref_in_the_token(tmp_path):
    store = accounts.AccountStore(tmp_path / "data" / "accounts.json")
    link = store.request_login(GOOD, ref="abcd123456")
    assert link is not None
    info = store.token_info(link.token)
    assert info == {"email": GOOD, "ref": "abcd123456"}


def test_request_login_without_ref_has_no_code(tmp_path):
    store = accounts.AccountStore(tmp_path / "data" / "accounts.json")
    link = store.request_login(GOOD)
    assert store.token_info(link.token) == {"email": GOOD, "ref": ""}


def test_token_info_of_unknown_token_is_empty(tmp_path):
    store = accounts.AccountStore(tmp_path / "data" / "accounts.json")
    assert store.token_info("нет-такого") == {}


def test_add_credits_by_slug(tmp_path):
    store = accounts.AccountStore(tmp_path / "data" / "accounts.json")
    account = store.grant(GOOD, 2)
    assert account is not None
    updated = store.add_credits(account.slug, 1)
    assert updated is not None
    assert updated.credits == 3


def test_add_credits_of_unknown_slug_is_none(tmp_path):
    store = accounts.AccountStore(tmp_path / "data" / "accounts.json")
    assert store.add_credits("nobody-1", 1) is None


# ------------------------------------------------------------- настройки


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    from factory.config import clear_settings_cache

    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def test_referrals_have_defaults(env):
    from factory.config import get_settings

    settings = get_settings()
    assert Path(settings.referrals_path).name == "referrals.json"
    assert settings.referral_reward == 1


def test_referrals_env_is_read(env, monkeypatch):
    from factory.config import clear_settings_cache, get_settings

    monkeypatch.setenv("FACTORY_REFERRALS_PATH", str(env / "ref" / "referrals.json"))
    monkeypatch.setenv("FACTORY_REFERRAL_REWARD", "4")
    clear_settings_cache()
    settings = get_settings()
    assert Path(settings.referrals_path) == env / "ref" / "referrals.json"
    assert settings.referral_reward == 4


def test_referrals_path_is_not_tenant_isolated(env, monkeypatch):
    from factory.config import clear_settings_cache, get_settings

    monkeypatch.setenv("FACTORY_TENANT_ID", "beta")
    clear_settings_cache()
    assert Path(get_settings().referrals_path) == Path("data/referrals.json")


# ------------------------------------------------------------- узел release


class _Gates:
    def load(self, gate_id: str):
        return None


def _deps(tmp_path: Path, *, reward: int = 1) -> SimpleNamespace:
    settings = SimpleNamespace(
        referrals_path=str(tmp_path / "data" / "referrals.json"),
        accounts_path=str(tmp_path / "data" / "accounts.json"),
        referral_reward=reward,
        factory_url="",
    )
    return SimpleNamespace(
        gates=_Gates(),
        workdir_root=str(tmp_path / "projects"),
        llm=SimpleNamespace(settings=settings),
    )


def _released(pid: str, tenant: str = "") -> dict:
    state: dict = {
        "project_id": pid,
        "ideas": [{"title": "Кофейная подписка", "description": "Три тарифа."}],
        "deploy_result": {"ok": True, "dry_run": False, "url": LIVE},
    }
    if tenant:
        state["tenant_id"] = tenant
    return state


def test_release_node_pays_the_inviter(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    store = referrals.ReferralStore(deps.llm.settings.referrals_path)
    invite = _invite(store, _owner_code(store))
    acc = accounts.AccountStore(deps.llm.settings.accounts_path)
    owner = acc.grant(OWNER, 2)
    assert owner is not None

    out = release_node(_released("coffee-1", invite.slug), deps)
    assert out["phase"] == "release"
    assert acc.by_email(OWNER).credits == 3


def test_release_node_pays_only_once(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    store = referrals.ReferralStore(deps.llm.settings.referrals_path)
    invite = _invite(store, _owner_code(store))
    acc = accounts.AccountStore(deps.llm.settings.accounts_path)
    acc.grant(OWNER, 2)

    release_node(_released("coffee-1", invite.slug), deps)
    release_node(_released("coffee-2", invite.slug), deps)
    assert acc.by_email(OWNER).credits == 3


def test_release_node_without_referral_pays_nothing(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    acc = accounts.AccountStore(deps.llm.settings.accounts_path)
    acc.grant(OWNER, 2)

    out = release_node(_released("coffee-3", accounts.slug_of(FRIEND)), deps)
    assert out["phase"] == "release"
    assert acc.by_email(OWNER).credits == 2


def test_release_node_without_tenant_skips_referrals(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    store = referrals.ReferralStore(deps.llm.settings.referrals_path)
    _invite(store, _owner_code(store))

    out = release_node(_released("coffee-4"), deps)
    assert out["phase"] == "release"
    assert store.total()["rewarded"] == 0


def test_release_node_unreleased_pays_nothing(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path)
    store = referrals.ReferralStore(deps.llm.settings.referrals_path)
    invite = _invite(store, _owner_code(store))
    acc = accounts.AccountStore(deps.llm.settings.accounts_path)
    acc.grant(OWNER, 2)

    out = release_node(
        {
            "project_id": "coffee-5",
            "tenant_id": invite.slug,
            "deploy_result": {"ok": True, "dry_run": True},
        },
        deps,
    )
    assert out["phase"] == "awaiting_release"
    assert acc.by_email(OWNER).credits == 2


def test_release_node_uses_the_reward_setting(tmp_path):
    from factory.graph.nodes import release_node

    deps = _deps(tmp_path, reward=3)
    store = referrals.ReferralStore(deps.llm.settings.referrals_path, reward=3)
    invite = _invite(store, _owner_code(store))
    acc = accounts.AccountStore(deps.llm.settings.accounts_path)
    acc.grant(OWNER, 1)

    release_node(_released("coffee-6", invite.slug), deps)
    assert acc.by_email(OWNER).credits == 4


# ------------------------------------------------------------- веб


@pytest.fixture()
def client(tmp_path, monkeypatch):
    workdir = tmp_path / "projects"
    monkeypatch.setenv("FACTORY_ENV", "test")
    monkeypatch.setenv("FACTORY_LLM_BACKEND", "mock")
    monkeypatch.setenv("FACTORY_WORKDIR_ROOT", str(workdir))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DB_PATH", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("FACTORY_GATES_DIR", str(tmp_path / "gates"))
    monkeypatch.setenv("FACTORY_ACCOUNTS_PATH", str(tmp_path / "data" / "accounts.json"))
    monkeypatch.setenv("FACTORY_REFERRALS_PATH", str(tmp_path / "data" / "referrals.json"))
    monkeypatch.chdir(tmp_path)

    from factory.config import clear_settings_cache

    clear_settings_cache()
    from fastapi.testclient import TestClient

    from factory.web.app import app

    with TestClient(app) as tc:
        yield tc
    clear_settings_cache()


@pytest.fixture()
def auth(client, monkeypatch):
    """Включить вход из UI: без него приглашать некого."""
    from factory.config import clear_settings_cache

    monkeypatch.setenv("FACTORY_ACCOUNTS_ENABLED", "true")
    clear_settings_cache()
    return monkeypatch


def _ref_file() -> Path:
    return Path("data") / "referrals.json"


def _acc_file() -> Path:
    return Path("data") / "accounts.json"


def _sign_in(client, email: str = GOOD, ref: str = "") -> dict:
    """Войти целиком: заявка (с кодом приглашения) -> ссылка -> аккаунт."""
    body: dict = {"email": email}
    if ref:
        body["ref"] = ref
    resp = client.post("/api/auth/login", json=body)
    assert resp.status_code == 202, resp.text
    token = resp.json()["path"].rsplit("/", 1)[-1]
    page = client.get(f"/auth/{token}")
    assert page.status_code == 200, page.text
    account = accounts.AccountStore(_acc_file()).by_email(email)
    assert account is not None
    return {"account": account.as_dict(), "page": page.text}


def test_login_page_with_ref_mentions_the_invitation(client, auth):
    page = client.get("/login?ref=abcd123456")
    assert page.status_code == 200
    assert "пришли по приглашению" in page.text
    assert "abcd123456" in page.text


def test_login_page_without_ref_has_no_invitation_note(client, auth):
    page = client.get("/login")
    assert page.status_code == 200
    assert "пришли по приглашению" not in page.text


def test_login_page_ignores_a_bad_ref(client, auth):
    page = client.get("/login?ref=мусор")
    assert page.status_code == 200
    assert "пришли по приглашению" not in page.text


def test_login_request_reports_the_owner_of_the_code(client, auth):
    store = referrals.ReferralStore(_ref_file())
    code = store.code_for(accounts.slug_of(OWNER))
    resp = client.post("/api/auth/login", json={"email": FRIEND, "ref": code})
    assert resp.status_code == 202
    assert resp.json()["ref"] == accounts.slug_of(OWNER)


def test_login_request_with_unknown_code_reports_nobody(client, auth):
    resp = client.post("/api/auth/login", json={"email": FRIEND, "ref": "abcd123456"})
    assert resp.status_code == 202
    assert resp.json()["ref"] == ""


def test_sign_in_by_link_records_the_invite(client, auth):
    store = referrals.ReferralStore(_ref_file())
    code = store.code_for(accounts.slug_of(OWNER))
    _sign_in(client, FRIEND, ref=code)
    invite = referrals.ReferralStore(_ref_file()).invite_of(accounts.slug_of(FRIEND))
    assert invite is not None
    assert invite.by == accounts.slug_of(OWNER)


def test_existing_account_is_not_counted_as_a_new_invite(client, auth):
    store = referrals.ReferralStore(_ref_file())
    code = store.code_for(accounts.slug_of(OWNER))
    _sign_in(client, FRIEND)
    _sign_in(client, FRIEND, ref=code)
    assert referrals.ReferralStore(_ref_file()).invite_of(accounts.slug_of(FRIEND)) is None


def test_sign_in_with_unknown_code_records_nothing(client, auth):
    _sign_in(client, FRIEND, ref="abcd123456")
    assert referrals.ReferralStore(_ref_file()).all_invites() == []


def test_auth_page_shows_the_referral_link(client, auth):
    done = _sign_in(client, OWNER)
    code = referrals.code_of(accounts.slug_of(OWNER))
    assert f"/login?ref={code}" in done["page"]


def test_referral_api_returns_link_and_stats(client, auth):
    owner = _sign_in(client, OWNER)["account"]
    store = referrals.ReferralStore(_ref_file())
    code = store.code_for(owner["slug"])
    _sign_in(client, FRIEND, ref=code)

    resp = client.get("/api/referral", headers={"Authorization": f"Bearer {owner['api_key']}"})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["code"] == code
    assert payload["path"] == f"/login?ref={code}"
    assert payload["invited"] == 1
    assert payload["released"] == 0
    assert payload["credits"] == 0


def test_referral_api_uses_the_public_url(client, auth, monkeypatch):
    from factory.config import clear_settings_cache

    owner = _sign_in(client, OWNER)["account"]
    monkeypatch.setenv("FACTORY_PUBLIC_URL", "https://factory.example.com")
    clear_settings_cache()
    resp = client.get("/api/referral", headers={"Authorization": f"Bearer {owner['api_key']}"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["url"].startswith("https://factory.example.com/login?ref=")


def test_referral_api_needs_a_key(client, auth):
    assert client.get("/api/referral").status_code == 401


def test_referral_api_is_off_without_accounts(client):
    assert client.get("/api/referral").status_code == 404


def test_account_view_carries_the_referral_block(client, auth):
    owner = _sign_in(client, OWNER)["account"]
    resp = client.get("/api/account", headers={"Authorization": f"Bearer {owner['api_key']}"})
    assert resp.status_code == 200, resp.text
    referral = resp.json()["referral"]
    assert referral["code"] == referrals.code_of(owner["slug"])
    assert referral["path"].startswith("/login?ref=")


# ------------------------------------------------------------- CLI


@pytest.fixture()
def cli(env, monkeypatch):
    monkeypatch.setenv("FACTORY_ACCOUNTS_PATH", str(env / "cli" / "accounts.json"))
    monkeypatch.setenv("FACTORY_REFERRALS_PATH", str(env / "cli" / "referrals.json"))
    monkeypatch.setenv("FACTORY_CLICKS_PATH", str(env / "cli" / "clicks.json"))
    from factory.config import clear_settings_cache

    clear_settings_cache()
    return SimpleNamespace(
        accounts=env / "cli" / "accounts.json",
        referrals=env / "cli" / "referrals.json",
    )


def test_cli_referral_link_prints_the_path(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["referral", "link", GOOD])
    assert result.exit_code == 0, result.output
    code = referrals.code_of(accounts.slug_of(GOOD))
    assert f"/login?ref={code}" in result.output
    assert "бесплатных забег" in result.output


def test_cli_referral_link_json_carries_the_code(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["referral", "link", GOOD, "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["slug"] == accounts.slug_of(GOOD)
    assert payload["code"] == referrals.code_of(accounts.slug_of(GOOD))
    assert payload["path"] == f"/login?ref={payload['code']}"
    assert payload["reward"] == 1


def test_cli_referral_link_rejects_a_bad_email(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["referral", "link", "не почта"])
    assert result.exit_code == 2
    assert not cli.referrals.exists()


def test_cli_referral_stats_says_when_empty(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["referral", "stats"])
    assert result.exit_code == 0, result.output
    assert "Приглашений пока нет" in result.output
    assert "K = 0.00" in result.output


def test_cli_referral_stats_prints_a_table(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    store = referrals.ReferralStore(cli.referrals)
    code = store.code_for(accounts.slug_of(OWNER))
    invite = store.register(code, accounts.slug_of(FRIEND))
    assert invite is not None
    store.claim_release(invite.slug, "coffee-1")

    result = CliRunner().invoke(app, ["referral", "stats"])
    assert result.exit_code == 0, result.output
    assert accounts.slug_of(OWNER) in result.output
    assert f"/login?ref={code}" in result.output
    assert "начислено забегов 1" in result.output


def test_cli_referral_stats_json_carries_k(cli):
    from typer.testing import CliRunner

    from factory.cli import app

    result = CliRunner().invoke(app, ["referral", "stats", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["owners"] == []
    assert payload["total"]["invited"] == 0
    assert payload["k"]["k"] == 0.0


def test_loop_k_helper_counts_releases_and_invites(cli):
    from factory.cli import _loop_k
    from factory.config import get_settings
    from factory.services import clicks, showcase

    s = get_settings()
    store = referrals.ReferralStore(cli.referrals)
    code = store.code_for(accounts.slug_of(OWNER))
    store.register(code, accounts.slug_of(FRIEND))
    accounts.AccountStore(cli.accounts).grant(OWNER, 1)
    clicks.record("coffee-1", path=s.clicks_path)
    pdir = Path(s.workdir_root) / "coffee-1"
    showcase.write_card(
        pdir,
        showcase.Card(
            project_id="coffee-1", title="Кофейная подписка", live_url=LIVE, released=True,
        ),
    )

    k = _loop_k(s)
    assert k.owners == 1
    assert k.releases == 1
    assert k.views == 1
    assert k.invites == 1
    assert k.k == 1.0
