#!/usr/bin/env bash
# Установка и обновление ClipCut Web.
#   curl -fsSL https://raw.githubusercontent.com/distortionupload/clipcut-web/main/install.sh | bash
# Повторный запуск той же командой обновляет до свежей версии (настройки и файлы сохраняются).
set -euo pipefail

REPO="${REPO:-distortionupload/clipcut-web}"
DIR="${DIR:-$HOME/clipcut-web}"
BRANCH="${BRANCH:-main}"

say() { printf '\033[1m%s\033[0m\n' "$*"; }
die() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

command -v docker >/dev/null || die "Не найден Docker. Установите его: https://docs.docker.com/engine/install/ и запустите скрипт снова."
SUDO=""
if ! docker info >/dev/null 2>&1; then
  command -v sudo >/dev/null || die "Нет доступа к Docker: запустите от root или добавьте себя в группу docker."
  SUDO="sudo"
  $SUDO docker info >/dev/null 2>&1 || die "Docker не запущен или нет прав."
fi
$SUDO docker compose version >/dev/null 2>&1 || die "Нужен Docker Compose v2 (команда «docker compose»)."

if [ -d "$DIR/.git" ] && command -v git >/dev/null; then
  say "Обновляю $DIR…"
  git -C "$DIR" pull --ff-only
elif command -v git >/dev/null && [ ! -e "$DIR" ]; then
  say "Скачиваю в $DIR…"
  git clone --depth 1 -b "$BRANCH" "https://github.com/$REPO.git" "$DIR"
else
  say "Скачиваю архив в $DIR…"
  tmp=$(mktemp -d)
  curl -fsSL "https://github.com/$REPO/archive/refs/heads/$BRANCH.tar.gz" | tar xz -C "$tmp" --strip-components=1
  mkdir -p "$DIR"
  cp -a "$tmp"/. "$DIR"/
  rm -rf "$tmp"
fi

cd "$DIR"
[ -f .env ] || cp .env.example .env
mkdir -p data
PORT=$(grep -E '^PORT=' .env | tail -1 | cut -d= -f2); PORT=${PORT:-8080}

say "Собираю и запускаю контейнер (первый раз 1–3 минуты)…"
$SUDO docker compose up -d --build

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
[ -n "$IP" ] || IP=$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
for _ in $(seq 1 30); do
  curl -fs -o /dev/null "http://127.0.0.1:$PORT/" 2>/dev/null && break
  [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/" 2>/dev/null)" = 401 ] && break
  sleep 2
done
echo
say "Готово! Откройте в браузере на любом устройстве в домашней сети:"
echo "    http://${IP:-IP-сервера}:$PORT"
echo
echo "Настройки: $DIR/.env (после правки: cd $DIR && $SUDO docker compose up -d)"
echo "Логи:      cd $DIR && $SUDO docker compose logs -f"
