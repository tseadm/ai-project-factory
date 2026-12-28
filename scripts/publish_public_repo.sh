#!/bin/sh
# Публикация фабрики в публичный репозиторий GitHub (L102).
#
# Зачем: в приватном репозитории минуты Actions платные, и CI не стартует
# («recent account payments have failed or your spending limit needs to be increased»).
# В публичном репозитории тот же workflow `.github/workflows/ci.yml` работает
# бесплатно и не требует ни одного секрета.
#
# Что делает:
#   1. читает токен владельца (файл или переменная окружения) и проверяет,
#      что токен принадлежит именно этому аккаунту;
#   2. создаёт публичный репозиторий (если его ещё нет);
#   3. добавляет remote `public` и пушит текущую ветку;
#   4. печатает ссылку на репозиторий и на Actions.
#
# Токен не попадает ни в `.git/config`, ни в список аргументов процессов:
# пароль отдаёт временный GIT_ASKPASS-хелпер, который удаляется по выходу.
#
# Использование:
#   sh scripts/publish_public_repo.sh tseadm
#   sh scripts/publish_public_repo.sh tseadm ai-project-factory
#   HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/publish_public_repo.sh tseadm
#
# Токен ищется в таком порядке:
#   $GITHUB_TOKEN (или $GH_TOKEN) → ~/.config/gh/<owner>.token → ~/.config/gh/token
# Права токена: classic — `repo` + `workflow`; fine-grained — Administration: read/write
# (создание репозитория) + Contents: read/write (пуш).

set -eu

OWNER="${1:-}"
REPO="${2:-ai-project-factory}"
BRANCH="${FACTORY_PUBLISH_BRANCH:-master}"
API="https://api.github.com"
TOKEN_FILE=""

die() { echo "ошибка: $*" >&2; exit 1; }

[ -n "$OWNER" ] || die "использование: sh scripts/publish_public_repo.sh <владелец> [репозиторий]"

# --- 1. токен (в вывод не попадает) ---------------------------------------
if [ -n "${GITHUB_TOKEN:-}" ]; then
  TOKEN="$GITHUB_TOKEN"
elif [ -n "${GH_TOKEN:-}" ]; then
  TOKEN="$GH_TOKEN"
else
  for candidate in "$HOME/.config/gh/$OWNER.token" "$HOME/.config/gh/token"; do
    if [ -f "$candidate" ]; then TOKEN_FILE="$candidate"; break; fi
  done
  [ -n "$TOKEN_FILE" ] || die "нет токена: положите его в ~/.config/gh/$OWNER.token (chmod 600) или задайте GITHUB_TOKEN"
  TOKEN=$(cat "$TOKEN_FILE")
fi
[ -n "$TOKEN" ] || die "токен пустой"

case "$TOKEN" in
  ghp_*|github_pat_*) ;;
  *) [ -n "$TOKEN_FILE" ] && die "в $TOKEN_FILE не токен GitHub (ожидается ghp_… или github_pat_…)" ;;
esac

# curl с токеном в заголовке из файла-описания: значение не печатаем и не кладём в argv.
AUTH_HDR=$(mktemp)
trap 'rm -f "$AUTH_HDR" "${API_OUT:-}" "${API_CODE_FILE:-}"; [ -n "${ASKPASS:-}" ] && rm -f "$ASKPASS"; [ -n "${ASKPASS_DIR:-}" ] && rm -rf "$ASKPASS_DIR"' EXIT INT TERM
chmod 600 "$AUTH_HDR"
printf 'Authorization: Bearer %s\n' "$TOKEN" > "$AUTH_HDR"

# Код ответа кладём в файл: функция часто вызывается внутри $(…), а переменная
# из подоболочки в родителя не вернётся (ровно на этом скрипт и падал).
api() {  # api METHOD PATH [JSON] -> печатает тело, код в $API_CODE_FILE
  method="$1"; path="$2"; body="${3:-}"
  if [ -n "$body" ]; then
    code=$(curl -sS -m 30 -o "$API_OUT" -w '%{http_code}' -X "$method" \
      -H @"$AUTH_HDR" -H 'Accept: application/vnd.github+json' \
      -H 'Content-Type: application/json' -d "$body" "$API$path")
  else
    code=$(curl -sS -m 30 -o "$API_OUT" -w '%{http_code}' -X "$method" \
      -H @"$AUTH_HDR" -H 'Accept: application/vnd.github+json' "$API$path")
  fi
  printf '%s' "$code" > "$API_CODE_FILE"
  cat "$API_OUT"
}

api_code() { cat "$API_CODE_FILE"; }

# --- 2. чей токен ---------------------------------------------------------
API_OUT=$(mktemp)
API_CODE_FILE=$(mktemp)
WHO=$(api GET /user)
LOGIN=$(printf '%s' "$WHO" | sed -n 's/.*"login": *"\([^"]*\)".*/\1/p' | head -1)
if [ -z "$LOGIN" ]; then
  echo "GitHub не принял токен: $WHO" >&2
  die "проверьте токен (истёк, отозван, скопирован не полностью?)"
fi
echo "токен принадлежит: $LOGIN"
[ "$LOGIN" = "$OWNER" ] || die "токен от $LOGIN, а репозиторий просили под $OWNER"

# --- 3. репозиторий -------------------------------------------------------
CREATED=$(api POST /user/repos "$(cat <<EOF
{"name": "$REPO", "private": false,
 "description": "AI Project Factory — фабрика проектов: идея → код → тесты → релиз. Публичное зеркало для CI.",
 "has_issues": true, "has_wiki": false}
EOF
)")
if [ "$(api_code)" = "201" ]; then
  echo "создан публичный репозиторий $OWNER/$REPO"
elif [ "$(api_code)" = "422" ]; then
  echo "репозиторий уже есть (или имя занято) — проверяю доступ"
  api GET "/repos/$OWNER/$REPO" >/dev/null
  [ "$(api_code)" = "200" ] || die "репозиторий $OWNER/$REPO недоступен этим токеном (http $(api_code))"
  echo "доступ к $OWNER/$REPO подтверждён"
else
  echo "$CREATED" >&2
  die "не удалось создать репозиторий (http $(api_code))"
fi

# --- 4. remote и push -----------------------------------------------------
URL="https://github.com/$OWNER/$REPO.git"
if git remote get-url public >/dev/null 2>&1; then
  git remote set-url public "$URL"
else
  git remote add public "$URL"
fi
echo "remote public → $URL"

# Пароль отдаёт временный askpass-скрипт: токен не попадает в .git/config и в argv.
ASKPASS_DIR=$(mktemp -d)
ASKPASS="$ASKPASS_DIR/askpass.sh"
if [ -z "$TOKEN_FILE" ]; then
  # токен пришёл из переменной окружения — кладём копию во временный файл
  TOKEN_FILE="$ASKPASS_DIR/token"
  printf '%s' "$TOKEN" > "$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
fi
cat > "$ASKPASS" <<EOF
#!/bin/sh
case "\$1" in
  *sername*) printf '%s\n' "$LOGIN" ;;
  *) cat "$TOKEN_FILE" ;;
esac
EOF
chmod 700 "$ASKPASS"

# `-c credential.helper=` гасит системный helper (osxkeychain/gh): без него git
# подставил бы сохранённые логины чужого аккаунта и получил 403.
echo "пушу $BRANCH → public"
GIT_ASKPASS="$ASKPASS" GIT_TERMINAL_PROMPT=0 \
  git -c credential.helper= push --no-verify public "$BRANCH"

echo
echo "готово:"
echo "  репозиторий: https://github.com/$OWNER/$REPO"
echo "  CI:          https://github.com/$OWNER/$REPO/actions"
echo "  клон/пуш:    git remote -v (origin — приватный, public — этот)"
