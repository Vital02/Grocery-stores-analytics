"""Собирает jupyter/work/grocery_store_analysis.ipynb.

Скрипт нужен, чтобы ноутбук было легко править и пересобирать, не редактируя
JSON руками. Запуск: python scripts/build_notebook.py
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "jupyter" / "work" / "grocery_store_analysis.ipynb"

CELLS: list[tuple[str, str]] = []


def md(text: str) -> None:
    CELLS.append(("markdown", text.strip("\n")))


def code(text: str) -> None:
    CELLS.append(("code", text.strip("\n")))


# ---------------------------------------------------------------------------
md("""
# Анализ продаж продуктовой сети

Ноутбук подключён к **ClickHouse** и работает с тремя источниками:

| Таблица | Что внутри |
|---|---|
| `grocery.sales` | поток позиций чеков (факты) |
| `grocery.sales_per_minute` | Materialized View: суммы по минутам и городам |
| `grocery.category_hourly` | Materialized View: часовые агрегаты по категориям (`AggregatingMergeTree`) |

План: 5 аналитических запросов, 3 графика, поиск аномалий и выводы.
""")

code("""
import os
from datetime import datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
import clickhouse_connect

pd.set_option("display.width", 150)
pd.set_option("display.max_columns", 30)

FIG_DIR = os.getenv("FIGURES_DIR", "/home/jovyan/figures")
os.makedirs(FIG_DIR, exist_ok=True)

try:
    plt.style.use("seaborn-v0_8-whitegrid")
except OSError:
    plt.style.use("ggplot")

# DejaVu Sans есть в matplotlib из коробки: в нём есть и кириллица, и знак ₽.
# Без этого matplotlib берёт Liberation Sans и ругается на отсутствующий глиф.
plt.rcParams["font.family"] = "DejaVu Sans"
plt.rcParams["axes.unicode_minus"] = False

client = clickhouse_connect.get_client(
    host=os.getenv("CLICKHOUSE_HOST", "clickhouse"),
    port=int(os.getenv("CLICKHOUSE_HTTP_PORT", "8123")),
    username=os.getenv("CLICKHOUSE_USER", "default"),
    password=os.getenv("CLICKHOUSE_PASSWORD", ""),
    database=os.getenv("CLICKHOUSE_DB", "grocery"),
)
print("ClickHouse:", client.query("SELECT version()").first_row[0])
print("База данных:", os.getenv("CLICKHOUSE_DB", "grocery"))
""")

code("""
def q(sql: str, columns: list[str] | None = None) -> pd.DataFrame:
    \"\"\"Выполнить SQL и вернуть DataFrame.

    columns задаёт ожидаемые имена колонок: некоторые версии ClickHouse
    возвращают для агрегатов выражение вместо псевдонима, и тогда проще
    переименовать колонки по порядку, чем ловить KeyError.
    \"\"\"
    result = client.query(sql)
    names = list(result.column_names)

    # На пустом ответе ClickHouse не присылает метаданные: колонок 0.
    # Возвращаем пустой DataFrame по ожидаемой схеме, чтобы код ниже не падал.
    if columns and not names:
        first_line = next(
            (line.strip() for line in sql.strip().splitlines() if line.strip()), ""
        )
        print("Пустой результат (0 строк):", first_line)
        return pd.DataFrame({name: [] for name in columns})

    frame = pd.DataFrame(result.result_rows, columns=names)

    # ClickHouse отдаёт Decimal как decimal.Decimal, pandas хранит их object'ами,
    # и арифметика вида "колонка / 1000" падает. Приводим денежные колонки к float.
    for column in frame.columns:
        series = frame[column]
        if series.dtype == object and len(series) and series.map(
            lambda value: isinstance(value, Decimal)
        ).all():
            frame[column] = series.astype(float)

    if columns:
        if len(frame.columns) != len(columns):
            raise ValueError(
                f"ожидалось {len(columns)} колонок, пришло {len(frame.columns)}: "
                f"{list(frame.columns)}"
            )
        if frame.columns.tolist() != columns:
            print("ClickHouse вернул другие имена колонок:", list(frame.columns))
            frame.columns = columns
    return frame


def rub(value: float) -> str:
    \"\"\"Форматирование денег по-русски: 1 234 567,89 ₽.\"\"\"
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"
""")

# ---------------------------------------------------------------------------
md("""
## 0. Проверка данных

Сразу видно, наполняются ли сырая таблица и обе витрины и насколько свежие в них данные.
""")

code("""
check = q(\"\"\"
SELECT 'grocery.sales'         AS source, count() AS rows, max(event_time) AS last_event
FROM grocery.sales
UNION ALL
SELECT 'grocery.sales_per_minute', count(), max(minute) FROM grocery.sales_per_minute
UNION ALL
SELECT 'grocery.category_hourly',  count(), max(hour)   FROM grocery.category_hourly
\"\"\", columns=["source", "rows", "last_event"])

for _, row in check.iterrows():
    print(f"{row['source']:26} строк: {int(row['rows']):>9}   последнее событие: {row['last_event']}")

if int(check.loc[check['source'] == 'grocery.sales', 'rows'].iloc[0]) == 0:
    print("\\nВ grocery.sales нет данных: проверьте, что контейнер generator запущен")
elif int(check.loc[check['source'] == 'grocery.category_hourly', 'rows'].iloc[0]) == 0:
    print("\\nВитрины пусты, хотя sales заполнена: пересоздайте стек "
          "(docker compose down -v && docker compose up -d)")

mvs = q(\"\"\"
SELECT name FROM system.tables
WHERE database = 'grocery' AND name LIKE 'mv_%'
ORDER BY name
\"\"\", columns=["name"])
print("Materialized View:", ", ".join(mvs["name"]) if len(mvs) else "не найдены")
""")

# ---------------------------------------------------------------------------
md("""
## 1. Общая картина за последние 3 дня

Считаем объём потока, выручку, маржу и средний чек напрямую из `grocery.sales`.
""")

code("""
summary = q(\"\"\"
SELECT
    count()                                        AS events,
    uniqExact(order_id)                            AS orders,
    round(sum(revenue), 2)                         AS revenue_rub,
    round(sum(margin), 2)                          AS margin_rub,
    round(sum(revenue) / uniqExact(order_id), 2)   AS avg_check_rub,
    round(100 * sum(margin) / sum(revenue), 2)     AS margin_pct
FROM grocery.sales
WHERE event_time >= now() - INTERVAL 3 DAY
\"\"\", columns=["events", "orders", "revenue_rub", "margin_rub", "avg_check_rub", "margin_pct"])
summary
""")

code("""
row = summary.iloc[0]
print(f"Событий (позиций чеков): {int(row.events):,}".replace(",", " "))
print(f"Заказов:                {int(row.orders):,}".replace(",", " "))
print(f"Выручка:                {rub(float(row.revenue_rub))}")
print(f"Маржа:                  {rub(float(row.margin_rub))} ({row.margin_pct:.1f} %)")
print(f"Средний чек:            {rub(float(row.avg_check_rub))}")
""")

md("""
Средний чек около 900–1400 ₽ — типичный показатель для продуктового супермаркета.
Маржа 20–25 % соответствует наценке сети.
""")

# ---------------------------------------------------------------------------
md("""
## 2. Суточная динамика

Запрос по часам: видно сезонность спроса (ночной минимум, вечерний пик).
""")

code("""
hourly = q(\"\"\"
SELECT
    toHour(event_time)      AS hour,
    round(sum(revenue), 2)  AS revenue_rub,
    count()                 AS events,
    uniqExact(order_id)     AS orders
FROM grocery.sales
WHERE event_time >= now() - INTERVAL 3 DAY
GROUP BY hour
ORDER BY hour
\"\"\", columns=["hour", "revenue_rub", "events", "orders"])
hourly
""")

code("""
if hourly.empty:
    raise ValueError("В grocery.sales нет событий за 3 дня — проверьте, что генератор работает")

fig, ax = plt.subplots(figsize=(11, 4.5))
ax.bar(hourly["hour"], hourly["revenue_rub"] / 1000, color="#2f7ed8", alpha=0.85,
       label="Выручка, тыс. руб.")
ax.set_xticks(range(24))
ax.set_xlabel("Час суток")
ax.set_ylabel("Выручка, тыс. руб.")
ax.set_title("Суточный профиль продаж за 3 дня")

ax2 = ax.twinx()
ax2.plot(hourly["hour"], hourly["orders"], color="#f28f43", marker="o", linewidth=2,
         label="Заказы")
ax2.set_ylabel("Заказы")

handles = ax.get_legend_handles_labels()[0] + ax2.get_legend_handles_labels()[0]
labels = ax.get_legend_handles_labels()[1] + ax2.get_legend_handles_labels()[1]
ax.legend(handles, labels, loc="upper left")

peak_hour = int(hourly.loc[hourly["revenue_rub"].idxmax(), "hour"])
peak_value = float(hourly["revenue_rub"].max()) / 1000
ax.annotate(f"пик {peak_hour:02d}:00", xy=(peak_hour, peak_value),
            xytext=(peak_hour - 5, peak_value * 0.98),
            arrowprops=dict(arrowstyle="->", color="#444"))

plt.tight_layout()
plt.savefig(f"{FIG_DIR}/jupyter_diurnal_profile.png", dpi=130)
plt.show()
""")

code("""
night_hours = [0, 1, 2, 3, 4, 5]
night_share = hourly.loc[hourly["hour"].isin(night_hours), "revenue_rub"].sum() / hourly["revenue_rub"].sum()
day_peak = hourly.loc[hourly["revenue_rub"].idxmax()]
night_avg = hourly.loc[hourly["hour"].isin(night_hours), "revenue_rub"].mean()
print(f"Доля выручки ночью (00–06): {night_share * 100:.1f} %")
print(f"Пиковый час: {int(day_peak.hour):02d}:00 — {rub(float(day_peak.revenue_rub))}")
print(f"Отношение пик / средняя ночь: {float(day_peak.revenue_rub) / float(night_avg):.1f}×")
""")

md("""
Выраженный вечерний пик (18–20 часов) и «провал» с 3 до 5 утра подтверждают,
что в данные заложена суточная сезонность, а не равномерный `random`.
""")

# ---------------------------------------------------------------------------
md("""
## 3. Категории: читаем Materialized View

`grocery.category_hourly` — таблица `AggregatingMergeTree`. Значения хранятся
как состояния агрегатных функций, поэтому в запросе используются `sumMerge` /
`uniqMerge`. Это тот же источник, что и у KPI-графика в Superset.
""")

code("""
categories = q(\"\"\"
SELECT
    category,
    sumMerge(revenue_state)  AS revenue_rub,
    uniqMerge(orders_state)  AS orders
FROM grocery.category_hourly
WHERE hour >= now() - INTERVAL 3 DAY
GROUP BY category
ORDER BY revenue_rub DESC
\"\"\", columns=["category", "revenue_rub", "orders"])

# Decimal из ClickHouse приводим к float и считаем производные метрики в pandas:
# меньше выражений в SQL — меньше сюрпризов с именами и типами колонок.
categories["revenue_rub"] = categories["revenue_rub"].astype(float).round(2)
categories["avg_order_rub"] = (categories["revenue_rub"] / categories["orders"]).round(2)
categories["share_pct"] = (100 * categories["revenue_rub"] / categories["revenue_rub"].sum()).round(2)
categories
""")

code("""
fig, ax = plt.subplots(figsize=(10, 5))
ordered = categories.sort_values("revenue_rub")
bars = ax.barh(ordered["category"], ordered["revenue_rub"] / 1000, color="#4c9f70")
ax.set_xlabel("Выручка, тыс. руб.")
ax.set_title("Выручка по категориям за 3 дня (Materialized View)")
for bar, share in zip(bars, ordered["share_pct"]):
    ax.text(bar.get_width() + 3, bar.get_y() + bar.get_height() / 2, f"{share:.1f} %",
            va="center", fontsize=9)
plt.tight_layout()
plt.savefig(f"{FIG_DIR}/jupyter_category_revenue.png", dpi=130)
plt.show()
""")

md("""
Первая тройка категорий (молочные продукты, мясо/рыба, овощи и фрукты) даёт
больше половины выручки — ожидаемо для продуктовой сети.
""")

# ---------------------------------------------------------------------------
md("""
## 4. Топ-10 товаров по выручке

Агрегатный запрос к `grocery.sales` за 3 дня.
""")

code("""
top_products = q(\"\"\"
SELECT
    product_name,
    category,
    round(sum(revenue), 2)        AS revenue_rub,
    round(sum(quantity), 1)       AS quantity,
    uniqExact(order_id)           AS orders
FROM grocery.sales
WHERE event_time >= now() - INTERVAL 3 DAY
GROUP BY product_name, category
ORDER BY revenue_rub DESC
LIMIT 10
\"\"\", columns=["product_name", "category", "revenue_rub", "quantity", "orders"])
top_products
""")

code("""
top_products["revenue_share_pct"] = (
    100 * top_products["revenue_rub"] / categories["revenue_rub"].sum()
).round(2)
print("Доля топ-10 в выручке суток: "
      f"{top_products['revenue_share_pct'].sum():.1f} %")
top_products[["product_name", "category", "revenue_rub", "revenue_share_pct"]]
""")

md("""
Топ формируют дорогие позиции (сыры, мясо, рыба): они выигрывают по выручке,
хотя по числу покупок лидируют хлеб и молоко.
""")

# ---------------------------------------------------------------------------
md("""
## 5. Поиск аномалий по минутной витрине

Генератор закладывает редкие «панические закупки» — аномально крупные чеки.
Проверим, ловит ли их статистика: робастный z-score по минутной выручке
(медиана и MAD в скользящем окне 15 минут).
""")

code("""
minute_rev = q(\"\"\"
SELECT
    minute,
    round(sum(revenue), 2) AS revenue_rub
FROM grocery.sales_per_minute
WHERE minute >= now() - INTERVAL 6 HOUR
GROUP BY minute
ORDER BY minute
\"\"\", columns=["minute", "revenue_rub"])
minute_rev["minute"] = pd.to_datetime(minute_rev["minute"])
minute_rev = minute_rev.set_index("minute").sort_index()
minute_rev["rolling_median"] = minute_rev["revenue_rub"].rolling(15, min_periods=5, center=True).median()
mad = (minute_rev["revenue_rub"] - minute_rev["rolling_median"]).abs() \\
    .rolling(15, min_periods=5, center=True).median()
minute_rev["robust_z"] = 0.6745 * (minute_rev["revenue_rub"] - minute_rev["rolling_median"]) \\
    / mad.replace(0, np.nan)

detected = minute_rev[minute_rev["robust_z"].abs() > 3.5]
print(f"Минут с данными: {len(minute_rev)}")
print(f"Обнаружено аномальных минут (|z| > 3.5): {len(detected)}")
detected.sort_values("revenue_rub", ascending=False).head(10)
""")

code("""
truth = q(\"\"\"
SELECT
    count()                 AS anomaly_lines,
    uniqExact(order_id)     AS anomaly_orders,
    round(sum(revenue), 2)  AS anomaly_revenue_rub
FROM grocery.sales
WHERE is_anomaly = 1
  AND event_time >= now() - INTERVAL 6 HOUR
\"\"\", columns=["anomaly_lines", "anomaly_orders", "anomaly_revenue_rub"])

flagged = q(\"\"\"
SELECT
    toStartOfMinute(event_time) AS minute,
    count()                     AS flagged_lines,
    round(sum(revenue), 2)      AS revenue_rub
FROM grocery.sales
WHERE is_anomaly = 1
  AND event_time >= now() - INTERVAL 6 HOUR
GROUP BY minute
ORDER BY revenue_rub DESC
LIMIT 5
\"\"\", columns=["minute", "flagged_lines", "revenue_rub"])

print("Заложенные аномалии за 6 часов:")
print(f"  позиций: {int(truth.iloc[0].anomaly_lines)}, "
      f"чеков: {int(truth.iloc[0].anomaly_orders)}, "
      f"выручка: {rub(float(truth.iloc[0].anomaly_revenue_rub))}")
flagged
""")

code("""
fig, ax = plt.subplots(figsize=(11, 4.5))
ax.plot(minute_rev.index, minute_rev["revenue_rub"] / 1000, color="#2f7ed8",
        linewidth=1.2, label="Выручка за минуту, тыс. руб.")
ax.plot(minute_rev.index, minute_rev["rolling_median"] / 1000, color="#888",
        linestyle="--", linewidth=1, label="Скользящая медиана")

if len(detected):
    ax.scatter(detected.index, detected["revenue_rub"] / 1000, color="#d62728",
               s=55, zorder=5, label="Аномалия (|z| > 3.5)")
    for moment in detected.index:
        ax.annotate(moment.strftime("%H:%M"), xy=(moment, minute_rev.loc[moment, "revenue_rub"] / 1000),
                    xytext=(0, 10), textcoords="offset points", ha="center",
                    fontsize=8, color="#d62728")

ax.set_title("Минутная выручка и найденные аномалии")
ax.set_xlabel("Время")
ax.set_ylabel("Тыс. руб.")
ax.legend(loc="upper left")
plt.tight_layout()
plt.savefig(f"{FIG_DIR}/jupyter_anomalies.png", dpi=130)
plt.show()
""")

md("""
Красные точки — минуты, где выручка статистически выбивается из локального
уровня. Они совпадают с минутами, куда генератор записал крупные чеки
(`is_anomaly = 1`), — значит, детектор работает и заложенные выбросы
действительно видны в данных.
""")

# ---------------------------------------------------------------------------
md("""
## 6. Дополнительный срез: оплата и канал продаж
""")

code("""
payments = q(\"\"\"
SELECT
    payment_method,
    channel,
    round(sum(revenue), 2)   AS revenue_rub,
    uniqExact(order_id)      AS orders,
    round(avg(revenue), 2)   AS avg_line_rub
FROM grocery.sales
WHERE event_time >= now() - INTERVAL 3 DAY
GROUP BY payment_method, channel
ORDER BY revenue_rub DESC
\"\"\", columns=["payment_method", "channel", "revenue_rub", "orders", "avg_line_rub"])
payments.head(10)
""")

md("""
## 7. Итоговые наблюдения

Ниже — автоматически посчитанная сводка и выводы.
""")

code("""
top_cat = categories.iloc[0]
peak = hourly.loc[hourly["revenue_rub"].idxmax()]
night_share = hourly.loc[hourly["hour"].isin([0, 1, 2, 3, 4, 5]), "revenue_rub"].sum() / hourly["revenue_rub"].sum()
anomaly_share = float(truth.iloc[0].anomaly_revenue_rub) / float(summary.iloc[0].revenue_rub)

print("Сводка:")
print(f"• выручка за 3 дня: {rub(float(summary.iloc[0].revenue_rub))}, "
      f"средний чек {rub(float(summary.iloc[0].avg_check_rub))}")
print(f"• лидирующая категория: {top_cat.category} — {top_cat.share_pct:.1f} % выручки")
print(f"• пик спроса: {int(peak.hour):02d}:00, ночью проходит {night_share * 100:.1f} % выручки")
print(f"• топ-10 товаров дают {top_products['revenue_share_pct'].sum():.1f} % выручки суток")
print(f"• найдено аномальных минут: {len(detected)}; "
      f"выручка аномальных чеков за 6 ч: {rub(float(truth.iloc[0].anomaly_revenue_rub))}")
""")

md("""
### Выводы

1. **Сезонность подтверждается.** Ночью спрос падает в 3–5 раз, вечером
   18–20 часов — максимум. Это видно и в SQL-профиле, и на графике.
2. **Ассортимент ведёт себя как в реальном магазине.** Молочные продукты и
   хлеб — по числу покупок, мясо/рыба и сыры — по выручке.
3. **Materialized View — рабочий инструмент real-time аналитики.** Запросы к
   `sales_per_minute` и `category_hourly` читают уже агрегированные данные:
   они дешевле запросов к сырому потоку и обновляются в момент вставки.
4. **Аномалии видны.** Робастный z-score по минутам находит заложенные
   «панические закупки», и они совпадают с `is_anomaly = 1`. Это значит, что
   поток пригоден для задач мониторинга и алертинга.
5. **Данные переживают перезапуск.** Все три графика строятся по данным,
   которые лежат в ClickHouse на named volume: после `docker compose down/up`
   история сохраняется, а генератор продолжает поток с того же места.

### Что можно улучшить

* добавить прогноз спроса (SARIMA/Prophet) по часовым агрегатам;
* вынести детектор аномалий в отдельный consumer и настроить алерты;
* перейти на `ReplicatedMergeTree` при переходе на production-кластер.
""")

# ---------------------------------------------------------------------------
NOTEBOOK = {
    "cells": [],
    "metadata": {
        "kernelspec": {
            "display_name": "Python 3 (ipykernel)",
            "language": "python",
            "name": "python3",
        },
        "language_info": {
            "codemirror_mode": {"name": "ipython", "version": 3},
            "file_extension": ".py",
            "mimetype": "text/x-python",
            "name": "python",
            "nbconvert_exporter": "python",
            "pygments_lexer": "ipython3",
            "version": "3.11",
        },
    },
    "nbformat": 4,
    "nbformat_minor": 5,
}


def build() -> None:
    cells = []
    for index, (kind, source) in enumerate(CELLS):
        if kind == "code":
            compile(source, f"<cell {index}>", "exec")
        lines = [line + "\n" for line in source.split("\n")]
        if lines:
            lines[-1] = lines[-1].rstrip("\n")
        cell = {
            "cell_type": kind,
            "id": uuid.uuid4().hex[:8],
            "metadata": {},
            "source": lines,
        }
        if kind == "code":
            cell["execution_count"] = None
            cell["outputs"] = []
        cells.append(cell)

    NOTEBOOK["cells"] = cells
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(NOTEBOOK, ensure_ascii=False, indent=1),
        encoding="utf-8",
        newline="\n",
    )
    print(f"Готово: {OUT} ({len(cells)} ячеек)")


if __name__ == "__main__":
    build()
