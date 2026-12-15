#!/usr/bin/env bash
# Резервная копия базы Bolta (PostgreSQL в docker-compose).
# Пример cron (ежедневно в 03:00):  0 3 * * * cd /opt/bolta && ./scripts/backup.sh
# Восстановление:  gunzip -c backups/bolta_YYYYmmdd_HHMM.sql.gz | docker compose exec -T db psql -U bolta bolta
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p backups
file="backups/bolta_$(date +%Y%m%d_%H%M).sql.gz"
docker compose exec -T db pg_dump -U bolta --clean --if-exists bolta | gzip > "$file"
# Храним 30 последних копий
ls -1t backups/bolta_*.sql.gz | tail -n +31 | xargs -r rm --
echo "backup saved: $file"
