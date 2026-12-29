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
