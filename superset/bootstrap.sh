#!/usr/bin/env bash
# =============================================================================
#  Старт Superset: миграции метабазы -> администратор -> роли -> gunicorn.
#  Скрипт идемпотентен: повторный запуск не ломает уже созданные объекты.
# =============================================================================
set -euo pipefail

ADMIN_USER="${SUPERSET_ADMIN_USER:-admin}"
ADMIN_PASSWORD="${SUPERSET_ADMIN_PASSWORD:-admin}"
ADMIN_EMAIL="${SUPERSET_ADMIN_EMAIL:-admin@example.com}"
ADMIN_FIRSTNAME="${SUPERSET_ADMIN_FIRSTNAME:-Superset}"
ADMIN_LASTNAME="${SUPERSET_ADMIN_LASTNAME:-Admin}"

echo "==> [superset] Миграции метабазы"
superset db upgrade

echo "==> [superset] Администратор ${ADMIN_USER}"
superset fab create-admin \
    --username "${ADMIN_USER}" \
    --firstname "${ADMIN_FIRSTNAME}" \
    --lastname "${ADMIN_LASTNAME}" \
    --email "${ADMIN_EMAIL}" \
    --password "${ADMIN_PASSWORD}" \
    || echo "    администратор уже существует — продолжаем"

echo "==> [superset] Инициализация ролей и разрешений"
superset init

echo "==> [superset] Запуск веб-сервера на :8088"
exec gunicorn \
    --bind 0.0.0.0:8088 \
    --workers 3 \
    --worker-class gthread \
    --threads 20 \
    --timeout 180 \
    --limit-request-line 0 \
    --limit-request-field_size 0 \
    "superset.app:create_app()"
