"""
Конфигурация Apache Superset для локального демо-стенда.

Все значения берутся из переменных окружения (docker-compose / .env),
в коде секретов нет.
"""
from __future__ import annotations

import os
from urllib.parse import quote_plus


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


# --------------------------------------------------------------------------
# Основное
# --------------------------------------------------------------------------
SECRET_KEY = _env("SUPERSET_SECRET_KEY", "dev-only-secret-change-me")

_postgres_user = _env("POSTGRES_USER", "superset")
_postgres_password = quote_plus(_env("POSTGRES_PASSWORD", "superset_secret"))
_postgres_host = _env("POSTGRES_HOST", "postgres")
_postgres_port = _env("POSTGRES_PORT", "5432")
_postgres_db = _env("POSTGRES_DB", "superset")

SQLALCHEMY_DATABASE_URI = (
    f"postgresql+psycopg2://{_postgres_user}:{_postgres_password}"
    f"@{_postgres_host}:{_postgres_port}/{_postgres_db}"
)

# --------------------------------------------------------------------------
# Redis: кэш метаданных и данных чартов
# --------------------------------------------------------------------------
_redis_host = _env("REDIS_HOST", "redis")
_redis_port = _env("REDIS_PORT", "6379")
_redis_password = quote_plus(_env("REDIS_PASSWORD", "redis_secret"))
REDIS_URL = f"redis://:{_redis_password}@{_redis_host}:{_redis_port}/0"

CACHE_CONFIG = {
    "CACHE_TYPE": "RedisCache",
    "CACHE_DEFAULT_TIMEOUT": 300,
    "CACHE_KEY_PREFIX": "superset_meta_",
    "CACHE_REDIS_URL": REDIS_URL,
}
DATA_CACHE_CONFIG = {
    "CACHE_TYPE": "RedisCache",
    "CACHE_DEFAULT_TIMEOUT": 60,
    "CACHE_KEY_PREFIX": "superset_data_",
    "CACHE_REDIS_URL": REDIS_URL,
}
FILTER_STATE_CACHE_CONFIG = {
    "CACHE_TYPE": "RedisCache",
    "CACHE_DEFAULT_TIMEOUT": 600,
    "CACHE_KEY_PREFIX": "superset_filter_",
    "CACHE_REDIS_URL": REDIS_URL,
}
EXPLORE_FORM_DATA_CACHE_CONFIG = {
    "CACHE_TYPE": "RedisCache",
    "CACHE_DEFAULT_TIMEOUT": 600,
    "CACHE_KEY_PREFIX": "superset_form_",
    "CACHE_REDIS_URL": REDIS_URL,
}

# --------------------------------------------------------------------------
# Поведение
# --------------------------------------------------------------------------
WTF_CSRF_ENABLED = True
WTF_CSRF_TIME_LIMIT = None

# Локальный стенд работает по http на localhost — CSP/Talisman отключаем.
TALISMAN_ENABLED = False
ENABLE_PROXY_FIX = True

# Драйвер ClickHouse (clickhouse-connect) не входит в whitelist «безопасных»
# драйверов Superset, поэтому проверку для локального демо отключаем.
PREVENT_UNSAFE_DB_CONNECTIONS = False

FEATURE_FLAGS = {
    "DASHBOARD_NATIVE_FILTERS": True,
    "DASHBOARD_NATIVE_FILTERS_SET": True,
    "DASHBOARD_CROSS_FILTERS": True,
    "ENABLE_TEMPLATE_PROCESSING": True,
    "HORIZONTAL_FILTER_BAR": True,
    "ALERT_REPORTS": False,
    "EMBEDDED_SUPERSET": False,
    "SQL_VALIDATORS_BY_ENGINE": False,
}

# Superset по умолчанию даёт 100k строк на запрос — для демо хватает 50k.
ROW_LIMIT = 50000
SUPERSET_WEBSERVER_TIMEOUT = 120
SQLLAB_TIMEOUT = 90

# Сколько строк показывать в таблицах по умолчанию.
DEFAULT_SQLLAB_LIMIT = 1000

# Не даём создавать «опасные» объекты из UI (демо, не прод).
ENABLE_UPLOADED_CSV = False

# Логи
LOG_LEVEL = _env("SUPERSET_LOG_LEVEL", "INFO")

# Ссылки в UI
APP_NAME = "Продуктовая сеть · BI"

# Часовой пояс дашбордов (совпадает с TZ ClickHouse).
DEFAULT_TIMEZONE = _env("TZ", "Asia/Vladivostok")

# Кэш результатов запросов держим коротким: данные «живые».
DATA_CACHE_CONFIG["CACHE_DEFAULT_TIMEOUT"] = _int("SUPERSET_DATA_CACHE_TTL", 60)

# Сессии
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = False
