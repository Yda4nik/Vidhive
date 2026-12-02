#!/usr/bin/env bash
# One-command installer for Vidhive (Linux / macOS).
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Yda4nik/Vidhive/main/install.sh | bash
# or from an unpacked release archive:
#   ./install.sh
set -euo pipefail

REPO_URL="${VIDHIVE_REPO_URL:-https://github.com/Yda4nik/Vidhive.git}"
TARGET_DIR="${VIDHIVE_DIR:-Vidhive}"

step() { printf "\n\033[1;34m>>> %s\033[0m\n" "$*"; }
ok()   { printf "\033[1;32m✔ %s\033[0m\n" "$*"; }
err()  { printf "\033[1;31m✖ %s\033[0m\n" "$*" >&2; exit 1; }

rand_hex() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$1"
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c "import secrets; print(secrets.token_hex($1))"
  else
    LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c "$(($1 * 2))"
  fi
}

# 1. Ensure Docker & Docker Compose are available
if ! command -v docker >/dev/null 2>&1; then
  if [ "$(uname -s)" = "Linux" ] && command -v curl >/dev/null 2>&1; then
    step "Docker не найден — устанавливаю Docker..."
    if [ "$(id -u)" -eq 0 ]; then
      curl -fsSL https://get.docker.com | sh
    elif command -v sudo >/dev/null 2>&1; then
      curl -fsSL https://get.docker.com | sudo sh
    else
      err "Установите Docker вручную: https://docs.docker.com/get-docker/"
    fi
  else
    err "Docker не найден. Установите Docker Desktop и повторите запуск."
  fi
fi

if ! docker compose version >/dev/null 2>&1; then
  err "Нужен Docker Compose v2 (команда 'docker compose')."
fi

if ! docker info >/dev/null 2>&1; then
  err "Демон Docker не запущен. Запустите Docker и повторите попытку."
fi

# 2. Obtain source if not already inside the repo
if [ ! -f "deploy/docker-compose.yml" ]; then
  if ! command -v git >/dev/null 2>&1; then
    step "Устанавливаю git..."
    if command -v apt-get >/dev/null 2>&1; then
      sudo apt-get update -y && sudo apt-get install -y git
    elif command -v dnf >/dev/null 2>&1; then
      sudo dnf install -y git
    elif command -v yum >/dev/null 2>&1; then
      sudo yum install -y git
    else
      err "Установите git вручную и повторите запуск."
    fi
  fi
  if [ -d "$TARGET_DIR/.git" ]; then
    step "Обновляю существующую папку $TARGET_DIR..."
    git -C "$TARGET_DIR" pull --ff-only
  else
    step "Скачиваю Vidhive в ./$TARGET_DIR..."
    git clone --depth 1 "$REPO_URL" "$TARGET_DIR"
  fi
  cd "$TARGET_DIR"
fi

# 3. Generate deploy/.env if missing
ENV_FILE="deploy/.env"
if [ ! -f "$ENV_FILE" ]; then
  step "Создаю $ENV_FILE со случайными ключами безопасности..."
  cp deploy/.env.example "$ENV_FILE"
  PG_PASS="$(rand_hex 16)"
  SEC_KEY="$(rand_hex 32)"
  AGT_TOK="$(rand_hex 32)"

  if sed --version >/dev/null 2>&1; then
    sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${PG_PASS}|" "$ENV_FILE"
    sed -i "s|^VIDHIVE_SECRET_KEY=.*|VIDHIVE_SECRET_KEY=${SEC_KEY}|" "$ENV_FILE"
    sed -i "s|^VIDHIVE_AGENT_TOKEN=.*|VIDHIVE_AGENT_TOKEN=${AGT_TOK}|" "$ENV_FILE"
  else
    sed -i '' "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${PG_PASS}|" "$ENV_FILE"
    sed -i '' "s|^VIDHIVE_SECRET_KEY=.*|VIDHIVE_SECRET_KEY=${SEC_KEY}|" "$ENV_FILE"
    sed -i '' "s|^VIDHIVE_AGENT_TOKEN=.*|VIDHIVE_AGENT_TOKEN=${AGT_TOK}|" "$ENV_FILE"
  fi
  chmod 600 "$ENV_FILE" || true
  ok "Файл $ENV_FILE создан."
else
  ok "Использую существующий $ENV_FILE."
fi

# 4. Build and start containers (migrations run automatically on coordinator startup)
step "Собираю и запускаю контейнеры Vidhive..."
(cd deploy && docker compose up --build -d)

# 5. Wait for coordinator health
step "Жду готовности координатора..."
READY=0
for _ in $(seq 1 45); do
  if command -v curl >/dev/null 2>&1 && curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 2
done

LAN_IP=""
if command -v hostname >/dev/null 2>&1; then
  LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
fi

echo ""
if [ "$READY" -eq 1 ]; then
  ok "Vidhive успешно запущен!"
else
  echo "Контейнеры запущены, координатор ещё прогревается (проверьте: cd deploy && docker compose logs -f coordinator)."
fi
echo "Откройте в браузере для первоначальной настройки (/setup):"
echo "  • Локально: http://localhost:8000"
if [ -n "$LAN_IP" ]; then
  echo "  • По сети:  http://${LAN_IP}:8000"
fi
