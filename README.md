# Продуктовая сеть: аналитика продаж

Учебный проект: end-to-end система сбора и анализа потока продаж продуктовой
сети. Генератор событий → ClickHouse → BI (Apache Superset) и Jupyter.

**Статус:** в работе. Полный пайплайн собран: генератор → ClickHouse (поток +
витрины) → дашборд Superset → Jupyter с аналитическим ноутбуком (6 запросов,
3 графика, поиск аномалий робастным z-score).

---

## Что уже сделано

- [x] Генератор потока продаж: сезонность, промо, аномалии, батчи, retry
- [x] Хранилище ClickHouse: схема, витрины, Materialized View
- [x] Superset: автосоздание дашборда (6 чартов, 2 фильтра)
- [x] Jupyter и ноутбук с анализом: сводка, суточный профиль, категории,
      топ-10 товаров, аномалии, срез по оплате и каналу + графики
- [ ] Makefile, smoke-тест, документация и скриншоты

## Быстрый старт

```bash
cp .env.example .env
docker compose up -d --build
```

| Сервис | URL | Логин / пароль |
|---|---|---|
| Superset | http://localhost:8088 | `admin` / `admin` |
| Jupyter | http://localhost:8888 | токен `grocery` |
| ClickHouse (HTTP) | http://localhost:8123 | `default` / `clickhouse_secret` |

Ноутбук: открыть http://localhost:8888/?token=grocery и выполнить
`work/grocery_store_analysis.ipynb` — графики сохраняются в `docs/screenshots/`.

## Дальше по плану

1. Makefile, smoke-тест, документация и скриншоты живого стенда.
2. Runbook по эксплуатации.
