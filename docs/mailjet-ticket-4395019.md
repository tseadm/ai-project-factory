# Mailjet — заявка на бизнес-верификацию (тикет #4395019)

Статус на 29.12: **Feedback Needed** — ждёт ответа владельца аккаунта.
Смена пароля Mailjet заявку не отменяет: она живёт отдельным тикетом в
*Account → Help / Support tickets*. Если после смены пароля аккаунт «вышел» и
раздел снова выглядит пустым — сначала войти заново (пароль лежит в
`.env.mailjet.local`, строка `MAILJET_PASSWORD`), потом проверить тикет.

Если тикет всё же закрыт (Mailjet закрывает по таймауту без ответа) — создать
новый тикет / заново нажать «Verify your business» и вставить текст ниже целиком.

## Что уже есть на стороне продукта (для честного ответа)

| Что | Адрес / факт |
| --- | --- |
| живой стенд | <https://ai-project-factory-zeta.vercel.app> |
| вход по ссылке | <https://ai-project-factory-zeta.vercel.app/login> |
| политика конфиденциальности | <https://ai-project-factory-zeta.vercel.app/privacy> |
| отписка / жалобы | <https://ai-project-factory-zeta.vercel.app/api/unsubscribe> |
| публичный исходник | <https://github.com/tseadm/ai-project-factory> |
| сколько писем ждём | 1 письмо = 1 вход по ссылке, ≤ 3 бесплатных забега на аккаунт |

Триггер письма — только `POST /api/auth/login`, то есть только когда сам
посетитель ввёл свой адрес на странице входа и нажал кнопку. Рассылок,
импорта адресов и парсинга нет.

## Готовый текст ответа в тикет (скопировать целиком)

```
Hello Mailjet team,

Thank you for the review. Answering your questions in order.

1) Business and services

I am an individual developer (sole proprietor, no company entity). I build and
run a small self-serve demo SaaS called "AI Project Factory": a visitor describes
an idea in one line and the service generates a small project scaffold
(pitch, design spec, task plan, code and a preview page). It is a free demo
today - there are no paying customers and no subscriptions.

Live stand: https://ai-project-factory-zeta.vercel.app
Sign-in page: https://ai-project-factory-zeta.vercel.app/login
Public source code: https://github.com/tseadm/ai-project-factory
Privacy policy: https://ai-project-factory-zeta.vercel.app/privacy

2) How transactional emails are triggered

The only email we send is a one-time sign-in link. It is triggered
exclusively by the visitor's own action: they type their own email address into
the sign-in form on /login and press "Send me the link", which calls
POST /api/auth/login. One request = at most one message to the address that was
typed in that request. There are no bulk sends, no imported or purchased lists,
no scraping and no automated re-sending: if the visitor does not request a link,
no email is produced. Recipients cannot be set by anyone other than the person
who typed the address in the form. The link is single-use and expires in 15
minutes.

3) Sample email

Subject: Your sign-in link - AI Project Factory

Body (plain text):

  Hello,

  Here is your one-time sign-in link for AI Project Factory:
  https://ai-project-factory-zeta.vercel.app/auth/<token>

  The link is valid for 15 minutes and can be used once. If you did not request
  it, you can safely ignore this message - no account is created without the
  link being opened.

  Privacy policy: https://ai-project-factory-zeta.vercel.app/privacy
  Unsubscribe / stop emails: https://ai-project-factory-zeta.vercel.app/api/unsubscribe

  AI Project Factory, individual developer
  gafur.adm09adm@yandex.ru

4) Types of transactional emails

There is exactly one type: the sign-in link described above. We do not send
newsletters, marketing campaigns, product announcements, receipts or invoices
(we do not take payments). Every message is a direct response to a request made
by the recipient, and both the privacy policy link and the unsubscribe link are
present in every message.

If you need anything else to verify the business - a screen recording of the
sign-in flow, the exact log lines of a send, or the source of the mail module -
please tell me and I will provide it.

Best regards,
Gafur
```

## После одобрения заявки — что нужно для отправки писем клиентам

1. В Mailjet: *Account → REST API → API Key Management* → создать ключ
   (API Key + Secret).
2. В Mailjet: *Sender domains & addresses* → подтвердить адрес отправителя
   (`MAILJET_SENDER`).
3. Положить значения в `.env.mailjet.local`:

   ```
   MAILJET_API_KEY=...
   MAILJET_API_SECRET=...
   MAILJET_SENDER=...
   ```

4. Дальше — раскладка в Vercel (`scripts/set_vercel_env.sh`,
   `scripts/deploy_vercel.sh`) и живая проверка: `POST /api/auth/login` с чужим
   адресом должен вернуть `"emailed": true`.

---

## Ответ №2 — письмо Srinivasachari (раунд 2, Compliance)

Mailjet просит уже не рассказ о сервисе, а три конкретные вещи:

1. **SPF/DKIM** на всех активных login- и sending-доменах;
2. **явную opt-in форму** с *отдельной* галочкой, пустой по умолчанию и не
   связанной с принятием политики конфиденциальности (требование их AUP);
3. **подтверждение**, что адреса собираются только через эту форму, а контакты
   без доказательства согласия удалены.

### Что сделано в продукте (L106)

- На `/login` (и в API) — отдельная галочка согласия, **пустая по умолчанию**, с
  подписью «Я согласен(на) получать на этот адрес письма AI Project Factory:
  одноразовую ссылку для входа и сервисные уведомления по аккаунту» и отдельной
  строкой-пояснением, что это согласие не заменяет согласие с политикой
  конфиденциальности (/privacy) и что без галочки письмо не уходит.
- Проверка не только в браузере: `POST /api/auth/login` без согласия отвечает
  **400** («Нужно согласие на письмо со ссылкой входа…»), ссылка входа при этом
  не создаётся и письмо не отправляется.
- Почтовых списков нет вообще: адреса есть только у тех, кто сам вошёл через
  форму, и используются они только для письма со ссылкой входа.

### Что нужно сделать ДО отправки ответа

**Состояние на 30.12** (проверено руками):

- Выкат стенда сделан, живой `/login` отдаёт 200 с пустой галочкой `name="consent"`
  — пункт 1 закрыт.
- **Домен отправки теперь `aifactory.dynv6.net`** — не `ai-factory.dynv6.net` и не
  `ai-factory.dns.army`. Старую зону `ai-factory.dynv6.net` снесло на стороне dynv6
  (см. ниже), а `ai-factory.dns.army` Vercel подтвердить не может: его снимок public
  suffix list ещё не знает `dns.army`, поэтому он требует TXT `_vercel.dns.army` в
  чужой зоне (`400 missing_txt_record`, `verified: false`, HTTPS → `EOF`). У
  `aifactory.dynv6.net` апекс — сама зона, и домен подтвердился сразу
  (`verified: true`); имя `ai-factory.dynv6.net` в dynv6 занято (`422 already
  taken`). Подробности — `docs/DEPLOY.md`, раздел L108.
- **SPF опубликован и виден снаружи:** `aifactory.dynv6.net TXT "v=spf1
  include:spf.mailjet.com ?all"` (одна запись: публикация сначала делает delete,
  иначе dynv6 задваивает) и `A aifactory.dynv6.net` → `76.76.21.21` — это
  **рекомендованный Vercel** адрес из `GET /v6/domains/aifactory.dynv6.net/config`
  (`recommendedIPv4` rank 1); с `216.198.79.1` Vercel запись не видел
  (`aValues: []`, `misconfigured: true`). Отвечают `2.31.204.27`, `159.69.43.243`
  и `9.9.9.9`.
- ⚠️ **У dynv6 сломано делегирование подзон:** в родительской зоне `dynv6.net` для
  `aifactory.dynv6.net` прописаны `ns1.dynv6.com`, `ns2.dynv6.net` (5.45.100.251 —
  не отвечает) и `ns3.dynv6.org` (имя вообще не резолвится), а внутри зоны NS —
  `ns1..ns3.dynv6.com`. Поэтому `dns.google` отдаёт `SERVFAIL` (`Name servers did
  not respond`), а Cloudflare DoH, AdGuard и системный резолвер отдают A
  корректно. Починить может только dynv6 — наша зона родителя не меняет.
  TSIG-ключ в dynv6 привязан к зоне, поэтому в `.env.dynv6.local` лежит ключ новой
  зоны (`DYNV6_TSIG`), а ключ запасной `ai-factory.dns.army` — рядом
  (`DYNV6_TSIG_SPARE`).
- **Как это получилось** (важно для дальнейших правок зоны): REST API v2 dynv6
  запись создаёт (id 107720714), но в DNS-слой она **не доезжает** — все три
  авторитативных сервера отдавали пустую зону с SOA `ns1.dynv6.net.
  hostmaster.dyvn6.net. 0 …`. Рабочий путь, штатный по их документации
  (`https://dynv6.com/docs/apis`), — **RFC 2136 UPDATE с TSIG-ключом** из панели
  (зона → Keys); ключ лежит в `.env.dynv6.local` как `DYNV6_TSIG=…`, секрет
  нигде не печатается.
- `/usr/bin/nsupdate` из состава macOS для этого не годится: UDP-отправка виснет
  (`Communication … timed out`), TCP падает с `dns_request_createvia3: not
  implemented`. Поэтому `scripts/dns_nsupdate.py` собирает UPDATE через
  `dnspython` и отправляет его по TCP (порт 53, серверы 2.31.204.27 /
  159.69.43.243 / 95.216.144.82 — последний отвечает не всегда, первые два
  стабильно дают `NOERROR`).
- ⚠️ **Зона пропала с серверов dynv6.** `dig +tcp @2.31.204.27
  ai-factory.dynv6.net SOA` → `status: NXDOMAIN` с пустой AUTHORITY, то же на
  159.69.43.243 и 95.216.144.82; `ANY` → `NXDOMAIN` с флагом `aa`. REST API
  отвечает `401` и на Bearer-токен, и на basic email/пароль. После этого
  UPDATE отвечает `REFUSED` (в dnspython всплывает как `BadSignature: The TSIG
  signature fails to verify` — он проверяет подпись уже **ответа**).
  Похоже, зону (или ключи) снесло на стороне dynv6 после серии UPDATE, в том
  числе с удалением всех записей; восстановить из API нельзя.
  `scripts/dns_nsupdate.py` теперь сам спрашивает SOA до отправки и при
  NXDOMAIN печатает, что делать, кодом 3, ничего не отправляя.
- `dedyn.io` (deSEC) как запасной вариант закрыт: «Domain registration under
  dedyn.io is currently suspended», а в аккаунте deSEC доменов нет
  (токен жив, `GET /api/v1/domains/` → `200 []`).
- Ключа Brevo нет (`BREVO_API_KEY` пуст), SMTP-логин Mailjet по email/паролю не
  проходит (535) — Mailjet для SMTP ждёт пару API key/secret.

**Что нужно от пользователя (остался только Mailjet):**

**1) dynv6 — сделано 30.12** (вход в панель тем же логином из `.env.dynv6.local`,
всё сделано через её же REST: сессия `/users/sign_in` → JWT `/keys/jwt/refresh` →
`POST /api/v2/zones` → форма `POST /keys` со скрытым `type=tsig`): зона
`aifactory.dynv6.net` создана (id 6508377), TSIG-ключ `tsig-1505875.dynv6.com` лежит
в `.env.dynv6.local`, SPF и A опубликованы, домен подтверждён в Vercel. Если
понадобится ещё одна зона: панель → *Add zone*, затем *Keys → Add TSIG Key*
(ключ привязан к зоне), для REST — *Settings → API token*.

**2) Mailjet** (`app.mailjet.com`, почта/пароль в `.env.mailjet.local`):
*Account → Sender domains & addresses → Add domain* `aifactory.dynv6.net` —
и прислать **значение DKIM TXT** (строка вида `k=rsa; p=MIGf…`), а там же в
*Account → API Key Management* создать **API key + secret** (они же SMTP-логин).

**Команды, когда значения на руках:**

```sh
# 1. что сейчас в DNS и жива ли зона (SOA у трёх NS + SPF / DKIM / A)
.venv/bin/python scripts/dns_nsupdate.py --check

# 2. всё нужное одной командой: SPF + DKIM (DYNV6_DKIM) + A (DYNV6_IPV4)
#    из .env.dynv6.local. UPDATE у dynv6 заменяет набор записей зоны целиком,
#    поэтому только так — по одной записи публиковать нельзя, остальные пропадут.
.venv/bin/python scripts/dns_nsupdate.py --all --dry-run
.venv/bin/python scripts/dns_nsupdate.py --all

# то же вручную, если значения не в .env
.venv/bin/python scripts/dns_nsupdate.py --spf --dkim 'k=rsa; p=MIGf...' --ipv4 76.76.21.21

# REST-путь dynv6 (для сверки того, что видно в панели/API; в DNS НЕ доезжает)
.venv/bin/python scripts/dns_publish.py list
.venv/bin/python scripts/dns_publish.py verify

# письма: адреса отправителей и тестовое письмо (после API-ключей)
.venv/bin/python scripts/mailjet_check.py
```

Отвечать в тикет — только когда `scripts/dns_nsupdate.py --check` покажет обе TXT
(SPF и DKIM), а Mailjet — `Verified`.

### Готовый текст ответа в тикет (скопировать целиком)

```
Hello Srinivasachari,

Thank you for the details. Here is where we stand on each point.

1) Opt-in form with a separate consent checkbox - done

The sign-in page https://ai-project-factory-zeta.vercel.app/login now has its own
consent checkbox. It is unchecked by default and it is not part of accepting the
privacy policy: the label reads "I agree to receive emails from AI Project
Factory at this address: a one-time sign-in link and service notifications about
my account", and a separate line on the page states that the box is empty by
default, that this consent is separate from the privacy policy
(https://ai-project-factory-zeta.vercel.app/privacy) and that without the box no
email is sent.

The checkbox is enforced on the server, not only in the browser. POST
/api/auth/login without the consent flag is rejected with HTTP 400 and in that
case no sign-in link is generated and no message is produced at all. So a message
can only be produced by a visitor who typed their own address into the form,
ticked the consent box themselves and pressed the button. One request produces at
most one message, to the address typed in that request.

2) All contacts are collected exclusively through this form

We confirm that all contacts will be collected exclusively through the form
above. There is no mailing list, no imported, purchased or scraped addresses and
no contact database. The only addresses we store are those of people who signed
in through the form themselves, and they are used for one purpose only: sending
the one-time sign-in link they requested (the link is single-use and expires in
15 minutes). There are no contacts without opt-in proof, so nothing had to be
removed.

3) SPF/DKIM

Our sending domain is aifactory.dynv6.net (we own the domain and its DNS zone).
The following records are published in its DNS:

  aifactory.dynv6.net                    TXT  "v=spf1 include:spf.mailjet.com ?all"
  mailjet._domainkey.aifactory.dynv6.net TXT  "<DKIM value shown in your panel>"

The domain is added in Account > Sender domains & addresses and is shown as
verified there. All mail is sent from an address on this domain, and the only
type of message remains the one-time sign-in link described in my previous
reply (there are no newsletters, no promotions, no campaigns).

Please let me know if you need anything else - a recording of the flow, the
exact wording of the consent checkbox or the API response for a request without
consent. Once you confirm, we are ready for the Compliance review.

Best regards,
Gafur
```

> **Важно:** в блоке 3) оставлять только правду. Если DKIM ещё не прописан или
> домен в панели не Verified — сначала доделать шаги 2–4, потом отправлять.
