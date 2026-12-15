#!/usr/bin/env bash
# Поднимает локальный PostgreSQL для тестов (облачная сессия Claude Code или машина разработчика)
# и создаёт базу bolta_test. Повторный запуск безопасен.
set -euo pipefail
PGROOT=${PGROOT:-/var/tmp/pg}
BIN=$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1)
export PATH="$BIN:$PATH"
URL=postgresql://postgres@localhost:5432/postgres

if pg_isready -h localhost -p 5432 -q; then
  echo "PostgreSQL уже работает"
else
  if [ ! -f "$PGROOT/data/PG_VERSION" ]; then
    mkdir -p "$PGROOT"
    chown -R postgres "$PGROOT" 2>/dev/null || true
    run() { if [ "$(id -u)" = 0 ]; then su postgres -c "$*"; else bash -c "$*"; fi; }
    run "$BIN/initdb -D $PGROOT/data -U postgres -A trust" >/dev/null
  fi
  run() { if [ "$(id -u)" = 0 ]; then su postgres -c "$*"; else bash -c "$*"; fi; }
  run "$BIN/pg_ctl -D $PGROOT/data -o '-k $PGROOT -p 5432 -c listen_addresses=localhost' -l $PGROOT/log -w start" >/dev/null
  echo "PostgreSQL запущен"
fi
psql "$URL" -tAc "SELECT 1 FROM pg_database WHERE datname='bolta_test'" | grep -q 1 \
  || psql "$URL" -qc "CREATE DATABASE bolta_test"
echo "База bolta_test готова"
