"""Каркас приложения: настоящие БД и вход, а не localStorage (L83).

До L83 продукт-«приложение» выезжал в свет с данными в `localStorage` и без
единого пользователя: L72 заводила базу и ключи, но код продукта мог их не
использовать. Владелец получал красивую страницу, в которой «аккаунт» — запись
в браузере, а «данные» пропадают вместе с вкладкой.

Здесь вход и БД — часть забега, а не надежда на модель:

* **требование к плану** — `plan_line(idea)` говорит планировщику, какие
  таблицы, роуты и правила безопасности обязательны;
* **каркас, который фабрика пишет сама** — `ensure()` кладёт `app/db.py`
  (`DATABASE_URL` с откатом на SQLite), `app/auth.py` (PBKDF2-хеш пароля и
  серверная сессия), `app/auth_routes.py` (`/api/auth/register|login|logout|me`),
  `app/main.py` (точка входа, если модель её не написала) и `tests/test_auth.py`.
  Написанное моделью не перетирается: файл с тем же именем остаётся её, а к
  существующему `app/main.py` каркас лишь подключает роутер входа;
* **проверка** — `check_scaffold()` детерминированно отвечает, есть ли в
  продукте база, вход, хеш пароля, сессия и тест на вход, и не лежит ли пароль
  в таблице открытым текстом; пропуски становятся `error` в верификаторе;
* **честная граница** — каркас даёт HTTP-вход и SQLite/`DATABASE_URL`, а не
  роли, восстановление пароля и письма: их по-прежнему пишет продукт.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.domain.idea import Idea
from factory.services import deps_manifest
from factory.services.infra_provision import AUTH_RE
from factory.services.product_kind import idea_text, is_app

logger = logging.getLogger(__name__)

# Таблицы и роуты, которые каркас считает обязательными для входа.
USERS_TABLE = "users"
SESSIONS_TABLE = "sessions"
AUTH_ROUTES = (
    "POST /api/auth/register",
    "POST /api/auth/login",
    "POST /api/auth/logout",
    "GET /api/auth/me",
)
# Файлы каркаса: путь в продукте -> содержимое (см. ниже).
DB_FILE = "app/db.py"
AUTH_FILE = "app/auth.py"
ROUTES_FILE = "app/auth_routes.py"
MAIN_FILE = "app/main.py"
INIT_FILE = "app/__init__.py"
TEST_FILE = "tests/test_auth.py"
SCAFFOLD_FILES = (INIT_FILE, DB_FILE, AUTH_FILE, ROUTES_FILE, MAIN_FILE, TEST_FILE)

# Признаки того, что продукт уже умеет вход и базу (ищем по всему продукту).
_DB_RE = re.compile(r"DATABASE_URL|sqlite3|sqlalchemy|psycopg|asyncpg", re.I)
_HASH_RE = re.compile(r"pbkdf2|bcrypt|argon2|scrypt|hashlib", re.I)
_SESSION_RE = re.compile(r"session|jwt|token", re.I)
_ROUTE_RE = re.compile(r"APIRouter|FastAPI|@app\.|@router\.", re.I)
_ENTRY_RE = re.compile(r"^\s*app\s*=\s*(?:FastAPI|Flask)\s*\(", re.M)
_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next",
})

# --------------------------------------------------------------------- тексты
# Каркас — обычный код продукта: его читают и правят как своё. Поэтому здесь
# нет ни ссылок на фабрику, ни магии: только stdlib + FastAPI.

_INIT_CODE = '''"""Пакет продукта: база (`db`) и вход (`auth`) — каркас фабрики (L83)."""
'''

_DB_CODE = '''"""Данные продукта: настоящая БД вместо localStorage (L83).

`DATABASE_URL` читается из окружения (`sqlite:///путь/к/файлу.db` или просто
путь). Переменной нет — работает SQLite в `data/app.db` рядом с продуктом.
Схема создаётся в `init_db()`; повторный вызов безопасен.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_PATH = "data/app.db"
ROOT = Path(__file__).resolve().parent.parent
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def db_path() -> Path:
    """Файл БД: из `DATABASE_URL`, иначе `data/app.db` в корне продукта."""
    raw = (os.getenv("DATABASE_URL") or "").strip()
    if raw.startswith("sqlite:///"):
        raw = raw[len("sqlite:///"):]
    elif raw.startswith("sqlite://"):
        raw = raw[len("sqlite://"):]
    if not raw:
        raw = DEFAULT_PATH
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def connect() -> sqlite3.Connection:
    """Соединение с БД продукта: строки читаются как словари."""
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """Создать таблицы. Вызывать можно сколько угодно раз."""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def execute(sql: str, params: tuple = ()) -> int:
    """Выполнить запись и вернуть id добавленной строки."""
    conn = connect()
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def query(sql: str, params: tuple = ()) -> list[dict]:
    """Прочитать строки как словари."""
    conn = connect()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()
'''

_AUTH_CODE = '''"""Вход в продукт: хеш пароля и серверная сессия (L83).

Пароль не хранится открытым текстом: PBKDF2-HMAC-SHA256, соль своя у каждого
пользователя. Сессия — случайный токен в таблице `sessions` (его легко погасить
на сервере), клиент получает его HttpOnly-cookie. Роуты — в `app/auth_routes.py`.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets

from app import db

ITERATIONS = 120_000
MIN_PASSWORD = 8
EMAIL_RE = re.compile(r"^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$")


def hash_password(password: str, *, salt: str = "") -> str:
    """`pbkdf2_sha256$<итерации>$<соль>$<хеш>` — соль своя у каждого пароля."""
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", str(password).encode("utf-8"), salt.encode("utf-8"), ITERATIONS
    )
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Сверить пароль с хешем за постоянное время."""
    parts = str(stored or "").split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", str(password).encode("utf-8"), parts[2].encode("utf-8"), iterations
    )
    return hmac.compare_digest(digest.hex(), parts[3])


def normalize_email(email: str) -> str:
    """Почта в том виде, в котором она хранится: нижний регистр, без пробелов."""
    return str(email or "").strip().lower()


def register(email: str, password: str) -> dict:
    """Завести пользователя. ValueError — почта занята или пароль слабый."""
    db.init_db()
    mail = normalize_email(email)
    if not EMAIL_RE.match(mail):
        raise ValueError("нужна корректная почта")
    if len(str(password or "")) < MIN_PASSWORD:
        raise ValueError(f"пароль короче {MIN_PASSWORD} символов")
    if db.query("SELECT id FROM users WHERE email = ?", (mail,)):
        raise ValueError("пользователь с такой почтой уже есть")
    user_id = db.execute(
        "INSERT INTO users (email, password_hash) VALUES (?, ?)",
        (mail, hash_password(password)),
    )
    return {"id": user_id, "email": mail}


def authenticate(email: str, password: str) -> dict | None:
    """Проверить почту и пароль. None — не совпало (без подсказки, что именно)."""
    db.init_db()
    rows = db.query(
        "SELECT id, email, password_hash FROM users WHERE email = ?",
        (normalize_email(email),),
    )
    if not rows:
        return None
    row = rows[0]
    if not verify_password(password, row["password_hash"]):
        return None
    return {"id": int(row["id"]), "email": row["email"]}


def create_session(user_id: int) -> str:
    """Выдать токен сессии: он живёт в таблице, а не в подписанной строке."""
    db.init_db()
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions (token, user_id) VALUES (?, ?)", (token, int(user_id)))
    return token


def user_by_token(token: str) -> dict | None:
    """Владелец токена или None, если такого токена нет."""
    if not token:
        return None
    rows = db.query(
        "SELECT u.id AS id, u.email AS email FROM sessions s "
        "JOIN users u ON u.id = s.user_id WHERE s.token = ?",
        (str(token),),
    )
    return {"id": int(rows[0]["id"]), "email": rows[0]["email"]} if rows else None


def logout(token: str) -> None:
    """Погасить токен: сессия удаляется, а не ждёт истечения."""
    if not token:
        return
    db.init_db()
    db.execute("DELETE FROM sessions WHERE token = ?", (str(token),))
'''

_ROUTES_CODE = '''"""Роуты входа продукта (L83): /api/auth/register|login|logout|me."""

from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request, Response

from app import auth

SESSION_COOKIE = "session"
router = APIRouter(prefix="/api/auth", tags=["auth"])


def _start(response: Response, user_id: int) -> None:
    """Завести сессию и положить её токен в HttpOnly-cookie."""
    token = auth.create_session(user_id)
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", path="/")


@router.post("/register", status_code=201)
def register(
    response: Response,
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
) -> dict:
    """Регистрация: завести пользователя и сразу войти."""
    try:
        user = auth.register(email, password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _start(response, user["id"])
    return {"user": user}


@router.post("/login")
def login(
    response: Response,
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
) -> dict:
    """Вход по почте и паролю."""
    user = auth.authenticate(email, password)
    if user is None:
        raise HTTPException(status_code=401, detail="неверная почта или пароль")
    _start(response, user["id"])
    return {"user": user}


@router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    """Выход: токен гасится на сервере и стирается из cookie."""
    auth.logout(request.cookies.get(SESSION_COOKIE, ""))
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@router.get("/me")
def me(request: Request) -> dict:
    """Кто вошёл: почта и id, либо 401."""
    user = auth.user_by_token(request.cookies.get(SESSION_COOKIE, ""))
    if user is None:
        raise HTTPException(status_code=401, detail="нужен вход")
    return {"user": user}
'''

_MAIN_CODE = '''"""Точка входа продукта (L83): /health и вход из `app/auth_routes.py`.

Запуск: `uvicorn app.main:app`. Таблицы создаются на старте, БД берётся из
`DATABASE_URL`, а без переменной — SQLite в `data/app.db`.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import db
from app.auth_routes import router as auth_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Поднять схему БД до первого запроса."""
    db.init_db()
    yield


app = FastAPI(title="Product API (L83)", lifespan=lifespan)
app.include_router(auth_router)


@app.get("/health")
def health() -> dict:
    """Жив ли сервис и какой файл БД используется."""
    return {"status": "ok", "db": str(db.db_path())}
'''

_TEST_CODE = '''"""Вход продукта (L83): регистрация, вход, «кто я», выход, хеш пароля.

Тест изолирован: своя временная БД на прогон, файл в рабочем каталоге не нужен.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, db  # noqa: E402
from app.main import app  # noqa: E402

EMAIL = "test@example.com"
PASSWORD = "secret123"


def test_register_login_me_logout(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'auth.db'}")
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

        created = client.post(
            "/api/auth/register", json={"email": "Test@Example.com", "password": PASSWORD}
        )
        assert created.status_code == 201
        assert created.json()["user"]["email"] == EMAIL
        assert client.get("/api/auth/me").json()["user"]["email"] == EMAIL

        client.post("/api/auth/logout")
        assert client.get("/api/auth/me").status_code == 401

        wrong = client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong"})
        assert wrong.status_code == 401
        entered = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
        assert entered.status_code == 200
        assert client.get("/api/auth/me").json()["user"]["email"] == EMAIL


def test_second_registration_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'auth.db'}")
    with TestClient(app) as client:
        first = client.post("/api/auth/register", json={"email": EMAIL, "password": PASSWORD})
        assert first.status_code == 201
        again = client.post("/api/auth/register", json={"email": EMAIL, "password": PASSWORD})
        assert again.status_code == 400


def test_password_is_not_kept_in_plaintext(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'auth.db'}")
    db.init_db()
    auth.register("plain@example.com", PASSWORD)
    row = db.query("SELECT password_hash FROM users WHERE email = ?", ("plain@example.com",))[0]
    assert PASSWORD not in row["password_hash"]
    assert row["password_hash"].startswith("pbkdf2_sha256$")
'''

# Что дописывается к существующему `app/main.py` модели: подключение роутера.
MAIN_TAIL = '''

# --- L83: каркас входа (дописано фабрикой; правьте как обычный код) ---
from app.auth_routes import router as _l83_auth_router  # noqa: E402

app.include_router(_l83_auth_router)
'''

FILES: dict[str, str] = {
    INIT_FILE: _INIT_CODE,
    DB_FILE: _DB_CODE,
    AUTH_FILE: _AUTH_CODE,
    ROUTES_FILE: _ROUTES_CODE,
    MAIN_FILE: _MAIN_CODE,
    TEST_FILE: _TEST_CODE,
}

# Признаки того, что вход уже подключён к приложению (тогда не трогаем main.py).
_WIRED_RE = re.compile(r"auth_routes|/api/auth|include_router\s*\(\s*_?l83", re.I)
# Готовый провайдер входа: хеш пароля и сессия живут у него, а не в коде продукта.
_EXTERNAL_AUTH_RE = re.compile(
    r"supabase|auth0|firebase|clerk|nextauth|keycloak|okta", re.I
)
# Как в коде называют регистрацию и вход (свои роуты или вызовы провайдера).
_REGISTER_RE = re.compile(r"register|sign_?up", re.I)
_LOGIN_RE = re.compile(r"login|sign_?in", re.I)


# ------------------------------------------------------------------ что нужно


def needs_db(idea: Idea | None) -> bool:
    """Приложению нужна база: у витрины и мобильного каркаса её нет."""
    return bool(idea is not None and is_app(idea))


def needs_auth(idea: Idea | None) -> bool:
    """Приложению нужен вход: в идее есть доступ, аккаунты, роли или регистрация."""
    if not needs_db(idea):
        return False
    return bool(AUTH_RE.search(idea_text(idea).lower()))


def plan_line(idea: Idea | None) -> str:
    """Строка для промпта планировщика (L83): что обязательно для входа и БД.

    Пустая, если приложению вход не нужен: лендингу и мобильному каркасу
    пользователи и таблицы не требуются, и путать план незачем.
    """
    if not needs_auth(idea):
        return ""
    return (
        "ВХОД И ДАННЫЕ (L83): приложению нужны настоящие пользователи и БД, а не "
        "localStorage. Обязательно в плане и в коде: таблица users (id, email "
        "UNIQUE, password_hash, created_at) и таблица sessions (token, user_id, "
        "created_at); пароль только в виде хеша (pbkdf2/bcrypt/argon2), никогда "
        "открытым текстом; сессия — случайный токен в таблице + HttpOnly-cookie; "
        "роуты POST /api/auth/register, POST /api/auth/login, POST /api/auth/logout, "
        "GET /api/auth/me; строка подключения читается из DATABASE_URL с откатом "
        "на SQLite. Файлы каркаса (app/db.py, app/auth.py, app/auth_routes.py, "
        "app/main.py, tests/test_auth.py) фабрика дописывает сама, если модель их "
        "не создала, — но план обязан на них опираться, а не дублировать иначе.\n"
    )


def requirements(idea: Idea | None) -> list[str]:
    """Короткий список того, что каркас считает обязательным (для отчётов)."""
    if not needs_auth(idea):
        return []
    return [
        f"таблицы {USERS_TABLE} и {SESSIONS_TABLE}",
        "хеш пароля (pbkdf2/bcrypt/argon2)",
        "сессия: токен в таблице + HttpOnly-cookie",
        *AUTH_ROUTES,
        f"тест на вход ({TEST_FILE})",
    ]


# ------------------------------------------------------------------- результат


@dataclass
class ScaffoldResult:
    """Итог дописывания каркаса: что создано, что уже было, что подключено."""

    applicable: bool = False
    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    wired: bool = False
    needs_manual: str = ""
    deps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "applicable": self.applicable,
            "created": list(self.created),
            "skipped": list(self.skipped),
            "wired": self.wired,
            "needs_manual": self.needs_manual,
            "deps": list(self.deps),
        }

    def note(self) -> str:
        """Строка для журнала: коротко и без пустых частей."""
        if not self.applicable:
            return ""
        parts: list[str] = []
        if self.created:
            parts.append("создано: " + ", ".join(self.created))
        if self.skipped:
            parts.append("оставлено как есть: " + ", ".join(self.skipped))
        if self.wired:
            parts.append("роутер входа подключён к app/main.py")
        if self.needs_manual:
            parts.append(self.needs_manual)
        if self.deps:
            parts.append("в requirements.txt: " + ", ".join(self.deps))
        return "; ".join(parts)


@dataclass
class ScaffoldReport:
    """Что нашла проверка каркаса: настоящие ли в продукте вход и БД."""

    applicable: bool = False
    has_db: bool = False
    has_auth: bool = False
    has_hash: bool = False
    has_session: bool = False
    has_auth_tests: bool = False
    external_auth: bool = False
    plaintext: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.gaps and not self.plaintext

    def as_dict(self) -> dict[str, Any]:
        return {
            "applicable": self.applicable,
            "ok": self.ok,
            "has_db": self.has_db,
            "has_auth": self.has_auth,
            "has_hash": self.has_hash,
            "has_session": self.has_session,
            "has_auth_tests": self.has_auth_tests,
            "external_auth": self.external_auth,
            "plaintext": list(self.plaintext),
            "gaps": list(self.gaps),
        }

    def as_lines(self) -> list[str]:
        """Строки отчёта: что есть, чего нет и где пароль открыт."""
        if not self.applicable:
            return ["вход и БД не требуются (это не приложение с доступом)"]
        if self.external_auth:
            hash_line = "хеш пароля: у провайдера входа"
            session_line = "сессия: у провайдера входа"
        else:
            hash_line = f"хеш пароля: {'да' if self.has_hash else 'нет'}"
            session_line = f"сессия: {'да' if self.has_session else 'нет'}"
        lines = [
            f"база: {'да' if self.has_db else 'нет'}",
            f"вход (роуты): {'да' if self.has_auth else 'нет'}",
            hash_line,
            session_line,
            f"тест на вход: {'да' if self.has_auth_tests else 'нет'}",
        ]
        for path in self.plaintext:
            lines.append(f"пароль открытым текстом: {path}")
        lines.extend(f"пропуск: {gap}" for gap in self.gaps)
        return lines


# -------------------------------------------------------------------- каркас


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _py_files(project_dir: Path, *, tests: bool = False) -> list[Path]:
    """Python-файлы продукта (без зависимостей и кэшей); tests=True — только тесты."""
    out: list[Path] = []
    try:
        candidates = sorted(project_dir.rglob("*.py"))
    except OSError:
        return out
    for path in candidates:
        parts = path.relative_to(project_dir).parts
        if any(part in _SKIP_DIRS for part in parts):
            continue
        name = path.name.lower()
        in_tests = "tests" in parts or name.startswith("test_")
        if tests != in_tests:
            continue
        out.append(path)
    return out


def _rel(project_dir: Path, path: Path) -> str:
    try:
        return str(path.relative_to(project_dir))
    except ValueError:
        return str(path)


def _write(path: Path, text: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return True
    except OSError as exc:
        logger.warning("Не удалось записать %s: %s", path, exc)
        return False


def ensure(project_dir: Path | str, idea: Idea | None = None, *,
           need_auth: bool | None = None) -> ScaffoldResult:
    """Дописать каркас входа и БД в продукт (L83).

    Ничего не перетирает: файл с тем же именем остаётся тем, что написал
    продукт. К существующему `app/main.py` подключается только роутер входа —
    и только если он похож на приложение FastAPI/Flask и вход ещё не подключён.
    """
    root = Path(project_dir)
    result = ScaffoldResult()
    needed = needs_auth(idea) if need_auth is None else bool(need_auth)
    if not root.is_dir():
        return result
    result.applicable = needed
    if not needed:
        return result

    for rel in SCAFFOLD_FILES:
        path = root / rel
        if path.is_file():
            result.skipped.append(rel)
            continue
        if _write(path, FILES[rel]):
            result.created.append(rel)

    main = root / MAIN_FILE
    body = _read(main)
    if body:
        if _WIRED_RE.search(body):
            result.wired = True
        elif _ENTRY_RE.search(body):
            if _write(main, body.rstrip("\n") + "\n" + MAIN_TAIL):
                result.wired = True
        else:
            result.needs_manual = (
                f"{MAIN_FILE} не похож на приложение FastAPI/Flask — роутер входа "
                f"подключите сами: app.include_router(app.auth_routes.router)"
            )

    if result.created:
        deps = deps_manifest.autofix_requirements(root)
        result.deps = list(deps.added)

    note = result.note()
    if note:
        logger.info("L83 каркас входа (%s): %s", root.name, note)
    return result


# ------------------------------------------------------------------ проверка


def _auth_area(text: str) -> bool:
    """Это код входа: есть и регистрация, и вход (свои роуты или провайдер)."""
    if not (_REGISTER_RE.search(text) and _LOGIN_RE.search(text)):
        return False
    return bool(_ROUTE_RE.search(text) or _EXTERNAL_AUTH_RE.search(text))


def check_scaffold(
    project_dir: Path | str,
    idea: Idea | None = None,
    *,
    need_auth: bool | None = None,
) -> ScaffoldReport:
    """Проверить по файлам продукта, есть ли в нём настоящие вход и БД (L83).

    Смотрит смысл, а не имена файлов: годится и каркас фабрики, и свой код
    продукта. Ничего не пишет и не запускает — только читает.
    """
    root = Path(project_dir)
    needed = needs_auth(idea) if need_auth is None else bool(need_auth)
    report = ScaffoldReport(applicable=needed)
    if not needed or not root.is_dir():
        return report

    code = _py_files(root)
    texts = {_rel(root, path): _read(path) for path in code}
    tests = {_rel(root, path): _read(path) for path in _py_files(root, tests=True)}

    report.has_db = any(_DB_RE.search(text) for text in texts.values())
    report.has_auth = any(_auth_area(text) for text in texts.values())
    report.external_auth = any(
        _EXTERNAL_AUTH_RE.search(text) and _auth_area(text) for text in texts.values()
    )
    report.has_hash = any(
        _HASH_RE.search(text) and "password" in text.lower() for text in texts.values()
    )
    report.has_session = any(
        _auth_area(text) and _SESSION_RE.search(text) for text in texts.values()
    )
    report.has_auth_tests = any(
        re.search(r"register|login|signin|sign_in", text, re.I) for text in tests.values()
    )
    report.plaintext = sorted(
        rel for rel, text in texts.items()
        if _plaintext_password(text)
    )
    if report.external_auth:
        # Готовый провайдер держит хеш и сессию на своей стороне: требовать свой
        # хеш и свою таблицу сессий с такого продукта — придирка, а не находка.
        report.has_hash = True
        report.has_session = True

    if not report.has_db:
        report.gaps.append(
            "в продукте нет ни одного обращения к БД: данные остаются в браузере "
            "(localStorage) и пропадают вместе с вкладкой — нужна таблица на "
            "DATABASE_URL/SQLite"
        )
    if not report.has_auth:
        report.gaps.append(
            "нет роутов входа: пользователя нельзя ни завести, ни опознать — нужны "
            "POST /api/auth/register, POST /api/auth/login, POST /api/auth/logout, "
            "GET /api/auth/me"
        )
    if not report.has_hash:
        report.gaps.append(
            "пароль нигде не хешируется (pbkdf2/bcrypt/argon2): он окажется в базе "
            "открытым текстом"
        )
    if not report.has_session:
        report.gaps.append(
            "нет сессии: после входа нечего предъявить серверу — нужен случайный "
            "токен в таблице sessions (или подписанный токен) и HttpOnly-cookie"
        )
    if not report.has_auth_tests:
        report.gaps.append(
            "вход не покрыт тестом: нужен хотя бы один тест на регистрацию и вход "
            f"({TEST_FILE} — для каркаса фабрики)"
        )
    return report


def _plaintext_password(text: str) -> bool:
    """Пароль кладут в таблицу как есть: запись в БД есть, хеша нет.

    Колонка `password_hash` считается честной: имя говорит, что там хеш, а само
    хеширование может жить в другом модуле (так устроен каркас фабрики).
    """
    low = text.lower()
    if "password" not in low:
        return False
    if _HASH_RE.search(text):
        return False
    if "password_hash" in low:
        return False
    return bool(re.search(r"insert\s+into|\.save\(|execute\(", low))
