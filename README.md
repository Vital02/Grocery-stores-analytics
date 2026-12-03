# Продуктовая сеть: аналитика продаж

Учебный проект: end-to-end система сбора и анализа потока продаж продуктовой
сети. Генератор событий → ClickHouse → BI (Apache Superset) и Jupyter.

**Статус:** в работе. Подключён BI: Superset стартует автоматически, по REST API
создаёт подключение к ClickHouse, датасеты, 6 визуализаций и дашборд
с двумя нативными фильтрами (период и категория).

---

## Что уже сделано

- [x] Генератор потока продаж: сезонность, промо, аномалии, батчи, retry
- [x] Хранилище ClickHouse: схема, витрины, Materialized View
- [x] Superset: образ, конфигурация (Postgres-метабаза, Redis-кэш)
- [x] Автосоздание дашборда через REST API (`superset/provision.py`)
- [x] docker-compose: 6 сервисов с healthcheck и порядком старта
- [ ] Ноутбук с анализом

## Быстрый старт

```bash
cp .env.example .env
docker compose up -d --build

# дождаться строки «Инициализация Superset завершена»
docker compose logs -f superset-init
```

Дашборд: **http://localhost:8088/superset/dashboard/grocery-sales-realtime/**
(логин `admin` / `admin`).

На дашборде: выручка по минутам и по категориям (из Materialized View),
KPI за последний час, способы оплаты, топ-10 товаров, выручка по городам.

## Дальше по плану

1. Jupyter: аналитические запросы и графики.
2. Документация, проверки и runbook.
