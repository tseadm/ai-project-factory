"""Отправка писем наружу: один надёжный SMTP-путь для всех агентов фабрики.

Раньше SMTP-код был продублирован в `GrowthAgent` и `Prospector` и оба
варианта страдали от одних и тех же наивных решений. Здесь собраны уроки
рабочего ящика из проекта exam-ace (там письма реально доходят):

* **TLS по порту.** 465 — это implicit TLS (`smtplib.SMTP_SSL`), остальные —
  `STARTTLS` + `ehlo()`. Плоский `SMTP` на 465 не работает никогда.
* **Второй порт.** Gmail принимает и 587 (STARTTLS), и 465 (implicit TLS), а
  «timed out» приходит то с одного, то с другого — это сеть по пути, а не
  адрес. Поэтому сетевая ошибка **до** передачи письма повторяется на втором
  стандартном порту.
* **После DATA повтора нет.** Если сервер уже принял письмо (флаг
  `delivered`), обрыв на `QUIT` не должен превращаться во второй экземпляр.
* **Ошибки логина не лечатся портом.** `SMTPAuthenticationError` и
  `SMTPRecipientsRefused` возвращаются сразу: второй порт даст ту же ошибку,
  а владельцу нужен текст про пароль/адрес, а не «нет доступных портов».
* **`Message-ID`, `Date`, `From` с именем.** Без них письмо чаще считают
  спамом; `Message-ID` к тому же попадает в аудит-запись как идентификатор.
* **Честная диагностика.** `probe_smtp()` проверяет TCP до сервера, чтобы
  «настроено» не путалось с «доходит»: хостинги часто блокируют 25/465/587.

Модуль никогда не бросает исключение наружу: результат — словарь
(`ok`, `message_id`, `port`, `mode`, `attempts`, `error`). Письмо — не повод
ронять граф.
"""

from __future__ import annotations

import logging
import smtplib
import socket
import ssl
from collections.abc import Iterable
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

from factory.services import journal

logger = logging.getLogger("factory.services.mail")

# Режимы TLS в настройках: auto (по порту), ssl/implicit, starttls, none/plain.
TLS_IMPLICIT = "implicit"
TLS_STARTTLS = "starttls"
TLS_NONE = "none"

# Стандартные порты SMTP: между ними и делается повторная попытка.
PORT_IMPLICIT = 465
PORT_STARTTLS = 587


@dataclass(frozen=True)
class MailConfig:
    """Настройки одного ящика. Пусто host/sender -> отправка невозможна."""

    host: str = ""
    port: int = PORT_STARTTLS
    user: str = ""
    password: str = ""
    sender: str = ""
    sender_name: str = ""
    timeout_seconds: float = 15.0
    tls: str = "auto"

    @property
    def configured(self) -> bool:
        """Есть ли куда и от кого отправлять (пароль не обязателен: бывает relay)."""
        return bool(self.host.strip() and self.sender.strip())

    @classmethod
    def from_settings(cls, settings: object) -> MailConfig:
        """Собрать из `Settings` (префикс FACTORY_), не падая на урезанных заглушках."""
        return cls(
            host=str(getattr(settings, "publish_email_smtp_host", "") or "").strip(),
            port=int(getattr(settings, "publish_email_smtp_port", PORT_STARTTLS) or PORT_STARTTLS),
            user=str(getattr(settings, "publish_email_user", "") or "").strip(),
            password=str(getattr(settings, "publish_email_password", "") or ""),
            sender=str(getattr(settings, "publish_email_from", "") or "").strip(),
            sender_name=str(getattr(settings, "publish_email_from_name", "") or "").strip(),
            timeout_seconds=float(getattr(settings, "publish_timeout_seconds", 15.0) or 15.0),
            tls=str(getattr(settings, "publish_email_smtp_tls", "auto") or "auto"),
        )


def tls_mode(port: int, tls: str = "auto") -> str:
    """Как защищать соединение: implicit | starttls | none.

    `auto` выбирает implicit TLS для 465 и STARTTLS для остальных портов —
    именно это делает рабочей самую частую связку `smtp.gmail.com:465`.
    """
    raw = (tls or "auto").strip().lower()
    if raw in ("ssl", "implicit", "smtps", TLS_IMPLICIT):
        return TLS_IMPLICIT
    if raw in ("none", "plain", "off", "0", "false", "no"):
        return TLS_NONE
    if raw == TLS_STARTTLS:
        return TLS_STARTTLS
    return TLS_IMPLICIT if int(port) == PORT_IMPLICIT else TLS_STARTTLS


def diallist(port: int, tls: str = "auto") -> list[tuple[str, int]]:
    """Порядок попыток: настроенный режим, затем второй стандартный порт.

    Повторяем только между 465 и 587: нестандартный порт (2525 у Render,
    корпоративный relay) означает конкретный сервер, и угадывать за него
    другой порт бессмысленно.
    """
    port = int(port)
    primary = tls_mode(port, tls)
    if primary == TLS_NONE:
        return [(TLS_NONE, port)]
    if port == PORT_IMPLICIT:
        return [(TLS_IMPLICIT, port), (TLS_STARTTLS, PORT_STARTTLS)]
    if port == PORT_STARTTLS:
        return [(TLS_STARTTLS, port), (TLS_IMPLICIT, PORT_IMPLICIT)]
    return [(primary, port)]


def build_message(
    cfg: MailConfig,
    *,
    to: str,
    subject: str,
    body: str,
    headers: dict[str, str] | None = None,
) -> EmailMessage:
    """Собрать письмо с обязательными заголовками (Message-ID, Date, From/To)."""
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.sender_name, cfg.sender)) if cfg.sender_name else cfg.sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = cfg.sender.split("@")[-1] if "@" in cfg.sender else "factory.local"
    msg["Message-ID"] = make_msgid(domain=domain or "factory.local")
    for key, value in (headers or {}).items():
        if value and key not in msg:
            msg[key] = value
    msg.set_content(body)
    return msg


def _tls_context() -> ssl.SSLContext:
    """TLS-контекст с проверкой сертификата и корневыми CA.

    На macOS с python.org-сборкой `ssl.create_default_context()` бывает пустым
    (не запускали «Install Certificates.command»): системных CA нет, и письмо
    падает с `CERTIFICATE_VERIFY_FAILED` ещё до логина. Тогда берём бандл
    `certifi` — тот же, что использует httpx; проверка сертификата остаётся
    включённой, просто появляются корни.
    """
    context = ssl.create_default_context()
    if context.cert_store_stats().get("x509_ca", 0):
        return context
    try:
        import certifi
    except ImportError:
        return context
    try:
        return ssl.create_default_context(cafile=certifi.where())
    except (OSError, ssl.SSLError):
        return context


def _deliver(cfg: MailConfig, message: EmailMessage, port: int, mode: str, state: dict) -> None:
    """Одна попытка. `state["delivered"]` ставится сразу после DATA.

    Флаг нужен внешнему циклу: если сервер уже принял письмо, повтор на другом
    порту отправил бы второй экземпляр.
    """
    timeout = max(1.0, float(cfg.timeout_seconds))
    context = _tls_context()
    if mode == TLS_IMPLICIT:
        client: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, port, timeout=timeout, context=context)
    else:
        client = smtplib.SMTP(cfg.host, port, timeout=timeout)
    try:
        with client as smtp:
            if mode == TLS_STARTTLS:
                smtp.starttls(context=context)
                smtp.ehlo()
            if cfg.user:
                smtp.login(cfg.user, cfg.password)
            smtp.send_message(message)
            state["delivered"] = True
    except Exception as exc:
        # Обрыв на прощании (QUIT) после DATA: письмо уже принято. Ошибка до
        # DATA — настоящая и должна дойти до вызывающего кода.
        if not state.get("delivered"):
            raise
        logger.info(
            "SMTP %s:%d: ошибка после передачи письма (%s: %s) — повтор не нужен",
            cfg.host, port, type(exc).__name__, exc,
        )


def _format_error(exc: BaseException, cfg: MailConfig) -> str:
    """Человекочитаемая причина: «порт закрыт» и «пароль не тот» — разное."""
    text = str(exc)
    low = text.lower()
    if isinstance(exc, smtplib.SMTPAuthenticationError) or "authentication" in low:
        return (
            f"SMTP {cfg.host}:{cfg.port} отклонил логин ({text[:160]}). "
            "Нужен пароль приложения (Gmail/Яндекс с 2FA обычный пароль не принимают)."
        )
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return f"SMTP {cfg.host}:{cfg.port} отклонил адресата: {text[:160]}"
    if "timed out" in low or isinstance(exc, TimeoutError):
        return (
            f"SMTP {cfg.host}:{cfg.port} не ответил за {cfg.timeout_seconds:.0f} с: "
            "похоже, провайдер/хостинг блокирует исходящий SMTP (25/465/587). "
            "Проверьте порт 2525 или используйте почтовый API по HTTPS."
        )
    if "network is unreachable" in low or "errno 101" in low:
        return (
            f"Сеть недоступна для {cfg.host}:{cfg.port}: порт закрыт хостингом "
            "(Render блокирует 25/465/587 и разрешает 2525)."
        )
    if isinstance(exc, ssl.SSLError):
        if "certificate verify failed" in low or "local issuer" in low:
            return (
                f"TLS-сертификат {cfg.host}:{cfg.port} не проверен ({text[:160]}): "
                "в интерпретаторе нет корневых сертификатов — macOS: "
                "«Install Certificates.command», либо `pip install certifi`."
            )
        return (
            f"TLS-рукопожатие с {cfg.host}:{cfg.port} не удалось ({text[:160]}): "
            "проверьте режим (465 — implicit TLS, 587 — STARTTLS)."
        )
    return f"{type(exc).__name__}: {text[:200]}"


def send_message(
    cfg: MailConfig,
    *,
    to: str,
    subject: str,
    body: str,
    headers: dict[str, str] | None = None,
) -> dict:
    """Отправить письмо. Никогда не бросает — возвращает результат словарём.

    Успех: `{"ok": True, "message_id", "port", "mode", "attempts"}`.
    Провал: `{"ok": False, "error", "kind": "auth" | "network" | "config"}`.
    """
    to = (to or "").strip()
    if not to:
        return {"ok": False, "kind": "config", "error": "не указан адресат"}
    if not cfg.configured:
        return {
            "ok": False,
            "kind": "config",
            "error": "SMTP не настроен: пусто publish_email_smtp_host или publish_email_from",
        }

    message = build_message(cfg, to=to, subject=subject, body=body, headers=headers)
    message_id = str(message.get("Message-ID", ""))
    state: dict = {"delivered": False}
    failures: list[str] = []
    attempts = 0
    for mode, port in diallist(cfg.port, cfg.tls):
        attempts += 1
        try:
            _deliver(cfg, message, port, mode, state)
        except (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused) as exc:
            # Порт тут ни при чём: второй адрес даст ту же ошибку, а владельцу
            # нужен текст про пароль/адресата, а не «нет доступных портов».
            error = _format_error(exc, cfg)
            logger.error("Письмо %s не отправлено: %s", to, error)
            return {
                "ok": False, "kind": "auth", "error": error,
                "message_id": message_id, "port": port, "mode": mode, "attempts": attempts,
            }
        except (smtplib.SMTPException, OSError) as exc:
            if state.get("delivered"):
                return {
                    "ok": True, "message_id": message_id, "port": port,
                    "mode": mode, "attempts": attempts,
                }
            failures.append(_format_error(exc, cfg))
            logger.warning("SMTP %s:%d (%s) не сработал: %s", cfg.host, port, mode, exc)
            continue
        return {
            "ok": True, "message_id": message_id, "port": port,
            "mode": mode, "attempts": attempts,
        }

    error = "; ".join(dict.fromkeys(failures)) or "SMTP: нет доступных портов"
    logger.error("Письмо %s не отправлено: %s", to, error)
    return {
        "ok": False, "kind": "network", "error": error,
        "message_id": message_id, "attempts": attempts,
    }


def probe_smtp(cfg: MailConfig, timeout_seconds: float = 5.0) -> dict:
    """Долетит ли письмо: TCP-проверка сервера (без логина и без письма).

    «Настроено» и «доходит» — разное: хостинги блокируют исходящие 25/465/587,
    и переменные окружения при этом выглядят совершенно здоровыми.
    """
    if not cfg.configured:
        return {
            "configured": False, "reachable": False,
            "detail": "SMTP не настроен: пусто publish_email_smtp_host или publish_email_from",
        }
    try:
        with socket.create_connection((cfg.host, int(cfg.port)), timeout=timeout_seconds):
            pass
    except OSError as exc:
        return {
            "configured": True, "reachable": False, "host": cfg.host, "port": cfg.port,
            "detail": (
                f"{type(exc).__name__}: {exc}. Порт часто блокирует провайдер или "
                "хостинг (25/465/587) — тогда нужен порт 2525 или почтовый API по HTTPS."
            ),
        }
    return {
        "configured": True, "reachable": True, "host": cfg.host, "port": cfg.port,
        "detail": f"TCP-соединение с {cfg.host}:{cfg.port} установлено",
    }


def check_login(cfg: MailConfig, timeout_seconds: float = 15.0) -> dict:
    """Пустят ли этот ящик: `AUTH` + `NOOP`, без отправки письма.

    Пароль приложения — единственное, что нельзя проверить на моках: до первого
    письма неверный пароль выглядит как «всё настроено» (порт открыт, хост
    отвечает). Логин-чек отделяет «сервер пустил» от «сервер отклонил пароль»
    до того, как фабрика напишет предприятию.

    Успех: `{"ok": True, "port", "mode", "attempts"}`.
    Провал: `{"ok": False, "error", "kind": "auth" | "network" | "config"}`.
    """
    if not cfg.configured:
        return {
            "ok": False, "kind": "config",
            "error": "SMTP не настроен: пусто publish_email_smtp_host или publish_email_from",
        }
    timeout = max(1.0, float(timeout_seconds))
    context = _tls_context()
    failures: list[str] = []
    attempts = 0
    for mode, port in diallist(cfg.port, cfg.tls):
        attempts += 1
        client: smtplib.SMTP
        if mode == TLS_IMPLICIT:
            client = smtplib.SMTP_SSL(cfg.host, port, timeout=timeout, context=context)
        else:
            client = smtplib.SMTP(cfg.host, port, timeout=timeout)
        try:
            with client as smtp:
                if mode == TLS_STARTTLS:
                    smtp.starttls(context=context)
                    smtp.ehlo()
                if cfg.user:
                    smtp.login(cfg.user, cfg.password)
                smtp.noop()
        except smtplib.SMTPAuthenticationError as exc:
            # Пароль не лечится портом: второй адрес даст ту же ошибку.
            error = _format_error(exc, cfg)
            logger.error("Логин %s отклонён: %s", cfg.user or cfg.sender, error)
            return {
                "ok": False, "kind": "auth", "error": error,
                "port": port, "mode": mode, "attempts": attempts,
            }
        except (smtplib.SMTPException, OSError) as exc:
            failures.append(_format_error(exc, cfg))
            logger.warning("SMTP %s:%d (%s): логин не проверен: %s", cfg.host, port, mode, exc)
            continue
        return {"ok": True, "port": port, "mode": mode, "attempts": attempts}
    error = "; ".join(dict.fromkeys(failures)) or "SMTP: нет доступных портов"
    logger.error("Логин %s не проверен: %s", cfg.user or cfg.sender, error)
    return {"ok": False, "kind": "network", "error": error, "attempts": attempts}


# --------------------------------------------------------------- пул ящиков

ACCOUNTS_VERSION = 1


def load_accounts(path: str | Path = "") -> list[MailConfig]:
    """Реестр дополнительных ящиков из JSON (`data/mail_accounts.json`).

    Формат — список объектов (или `{"version": 1, "accounts": [...]}`)::

        [{"from": "gafur.adm.main@gmail.com", "host": "smtp.gmail.com",
          "port": 465, "user": "gafur.adm.main@gmail.com",
          "password": "<пароль приложения>", "sender_name": "Владелец"}]

    Запись с `"enabled": false` остаётся в реестре, но в пул не попадает: так
    ящик выводят из ротации, пока нет пароля приложения или доступа к номеру.

    Файл лежит в `data/` (каталог в `.gitignore`): пароли приложений — секреты,
    им не место в репозитории и в `.env.example`. Отсутствие или порча файла —
    не ошибка: пула просто нет, письма идут с ящика из переменных окружения.
    """
    raw = str(path or "").strip()
    if not raw:
        return []
    target = Path(raw)
    # L74: реестр ящиков — файл или Postgres (journal.py). При недоступной базе
    # честно работаем без пула: письма идут с ящика из окружения, дублей нет.
    try:
        payload = journal.read(journal.MAIL_ACCOUNTS, target)
    except journal.JournalUnavailable as exc:
        logger.warning("Реестр ящиков не прочитан из Postgres: %s", exc)
        return []
    if payload is None:
        return []
    rows = payload.get("accounts") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    accounts: list[MailConfig] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("enabled") is False:
            logger.info(
                "Ящик %s пропущен: enabled=false",
                str(row.get("from") or row.get("user") or "?").strip(),
            )
            continue
        try:
            accounts.append(
                MailConfig(
                    host=str(row.get("host") or "").strip(),
                    port=int(row.get("port") or PORT_STARTTLS),
                    user=str(row.get("user") or row.get("from") or "").strip(),
                    password=str(row.get("password") or ""),
                    sender=str(row.get("from") or row.get("sender") or "").strip(),
                    sender_name=str(row.get("sender_name") or "").strip(),
                    timeout_seconds=float(row.get("timeout_seconds") or 15.0),
                    tls=str(row.get("tls") or row.get("smtp_tls") or "auto"),
                )
            )
        except (TypeError, ValueError) as exc:
            logger.warning("Ящик из %s пропущен: %s", target, exc)
    return accounts


class MailPool:
    """Пул ящиков-отправителей с ротацией по фактической нагрузке за сутки.

    Зачем: один ящик на холодную рассылку упирается в суточный лимит
    провайдера (Gmail ~500 писем, Яндекс меньше) и в спам-фильтры. Пул отдаёт
    письмо **наименее загруженному за сутки** ящику — счётчики берутся из
    общего журнала [`SentLedger`], поэтому ротация честная: она считает
    реально ушедшие письма, а не попытки и не dry-run.
    """

    def __init__(self, accounts: Iterable[MailConfig] | MailConfig | None = None):
        if accounts is None:
            candidates: Iterable[MailConfig] = ()
        elif isinstance(accounts, MailConfig):
            candidates = (accounts,)
        else:
            candidates = accounts
        seen: set[str] = set()
        items: list[MailConfig] = []
        for cfg in candidates:
            sender = (cfg.sender or "").strip().lower()
            if not cfg.configured or sender in seen:
                continue
            seen.add(sender)
            items.append(cfg)
        self.accounts: tuple[MailConfig, ...] = tuple(items)

    def __len__(self) -> int:
        return len(self.accounts)

    @property
    def configured(self) -> bool:
        """Есть ли хотя бы один готовый к отправке ящик."""
        return bool(self.accounts)

    @property
    def senders(self) -> list[str]:
        return [cfg.sender for cfg in self.accounts]

    def pick(self, ledger: object | None = None) -> MailConfig | None:
        """Наименее загруженный за сутки ящик. `None` — пул пуст.

        При равенстве счётчиков берётся первый в списке: после первого же
        письма счётчики разойдутся, и следующее письмо уйдёт из другого ящика —
        так и получается round-robin без отдельного состояния.
        """
        if not self.accounts:
            return None
        counter = getattr(ledger, "count_today_sender", None)
        if not callable(counter):
            return self.accounts[0]
        best = self.accounts[0]
        best_count: int | None = None
        for cfg in self.accounts:
            try:
                count = int(counter(cfg.sender))
            except Exception:  # noqa: BLE001 — журнал недоступен: считаем «ноль»
                count = 0
            if best_count is None or count < best_count:
                best, best_count = cfg, count
        return best

    @classmethod
    def from_settings(cls, settings: object) -> MailPool:
        """Пул из настроек: основной ящик из env + реестр `data/mail_accounts.json`."""
        accounts: list[MailConfig] = [MailConfig.from_settings(settings)]
        accounts.extend(
            load_accounts(getattr(settings, "publish_email_accounts_path", "") or ""),
        )
        return cls(accounts)

    @classmethod
    def of(cls, *configs: MailConfig) -> MailPool:
        """Пул из явных конфигураций (тесты, CLI)."""
        return cls(configs)
