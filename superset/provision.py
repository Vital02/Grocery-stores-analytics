"""Автоматическая инициализация Superset «с нуля».

Скрипт идемпотентен и выполняется одноразовым сервисом superset-init:
  1) ждёт готовности Superset и логинится под администратором;
  2) создаёт подключение к ClickHouse (драйвер clickhouse-connect);
  3) создаёт датасеты grocery.sales / sales_per_minute / category_hourly / products;
  4) создаёт 5 визуализаций (временной ряд, bar по категориям, pie по оплате,
     таблица топ-N, KPI на данных Materialized View);
  5) собирает дашборд и настраивает нативные фильтры (период + категория).

Ничего не делается руками — требование приёмки «инициализация автоматическая».
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from typing import Any
from urllib.parse import quote

import requests

logging.basicConfig(
    level=os.getenv("PROVISION_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-7s provision: %(message)s",
    stream=sys.stdout,
)
LOG = logging.getLogger("provision")

SUPERSET_URL = os.getenv("SUPERSET_URL", "http://superset:8088").rstrip("/")
ADMIN_USER = os.getenv("SUPERSET_ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("SUPERSET_ADMIN_PASSWORD", "admin")

CH_HOST = os.getenv("CLICKHOUSE_HOST", "clickhouse")
CH_PORT = os.getenv("CLICKHOUSE_HTTP_PORT", "8123")
CH_DB = os.getenv("CLICKHOUSE_DB", "grocery")
CH_USER = os.getenv("CLICKHOUSE_USER", "default")
CH_PASSWORD = os.getenv("CLICKHOUSE_PASSWORD", "")

DB_NAME = "ClickHouse · продуктовые продажи"
DASHBOARD_TITLE = "Продуктовая сеть: продажи в реальном времени"
DASHBOARD_SLUG = "grocery-sales-realtime"

LOGIN_TIMEOUT_SEC = 300
REQUEST_TIMEOUT_SEC = 60

# ---------------------------------------------------------------------------
# Относительные диапазоны времени
# ---------------------------------------------------------------------------
# ВАЖНО: нельзя писать просто "Last 6 hours".
# В Superset `get_since_until()` по умолчанию подставляет relative_end="today",
# а "today" разворачивается в НАЧАЛО текущих суток, а не в текущий момент:
#
#     _relative_end = relative_end if relative_end else "today"
#     if time_range.startswith("Last") and " : " not in time_range:
#         time_range = time_range + " : " + _relative_end   # "Last 6 hours : today"
#
# То есть «Last 6 hours» — это окно, ЗАКОНЧИВШЕЕСЯ в полночь. После наступления
# новых суток оно целиком уходит в прошлое, и графики пустеют (именно так
# «пропадали» выручка по минутам, категориям и городам).
# Явное «: now» фиксирует конец окна на текущем моменте, и диапазон остаётся
# живым: "now - 6 hours : now" -> ровно 6 часов, заканчивающиеся сейчас.
TIME_RANGE_1H = "now - 1 hour : now"
TIME_RANGE_6H = "now - 6 hours : now"
TIME_RANGE_12H = "now - 12 hours : now"
TIME_RANGE_24H = "now - 24 hours : now"


# ---------------------------------------------------------------------------
# HTTP-клиент Superset
# ---------------------------------------------------------------------------
class SupersetError(RuntimeError):
    pass


class SupersetClient:
    def __init__(self, base_url: str, username: str, password: str) -> None:
        self.base_url = base_url
        self.username = username
        self.password = password
        self.session = requests.Session()
        self.token: str | None = None

    # ---------------------------------------------------------------- авторизация
    def wait_for_health(self, timeout: float = LOGIN_TIMEOUT_SEC) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                response = self.session.get(f"{self.base_url}/health", timeout=5)
                if response.status_code == 200:
                    LOG.info("Superset доступен: %s", self.base_url)
                    return
            except requests.RequestException:
                pass
            time.sleep(3)
        raise SupersetError(f"Superset не поднялся за {timeout:.0f} с")

    def login(self) -> None:
        payload = {
            "username": self.username,
            "password": self.password,
            "provider": "db",
            "refresh": True,
        }
        last_error: Exception | None = None
        for attempt in range(1, 31):
            try:
                response = self.session.post(
                    f"{self.base_url}/api/v1/security/login",
                    json=payload,
                    timeout=REQUEST_TIMEOUT_SEC,
                )
                if response.status_code == 200:
                    self.token = response.json()["access_token"]
                    self.session.headers["Authorization"] = f"Bearer {self.token}"
                    self.refresh_csrf_token()
                    LOG.info("Авторизация выполнена (попытка %d)", attempt)
                    return
                last_error = SupersetError(
                    f"login {response.status_code}: {response.text[:200]}"
                )
            except requests.RequestException as exc:  # сеть ещё поднимается
                last_error = exc
            time.sleep(3)
        raise SupersetError(f"Не удалось авторизоваться в Superset: {last_error}")

    def refresh_csrf_token(self) -> None:
        """Получить CSRF-токен для изменяющих запросов.

        Superset проверяет CSRF даже при авторизации по JWT: логин заводит
        сессионную cookie, и без заголовка X-CSRFToken POST/PUT отвечают
        «The CSRF token is missing». Токен привязан к сессии, поэтому берём его
        сразу после логина.
        """
        try:
            response = self.session.get(
                f"{self.base_url}/api/v1/security/csrf_token/",
                timeout=REQUEST_TIMEOUT_SEC,
            )
        except requests.RequestException as exc:
            LOG.warning("CSRF-токен не получен: %s", exc)
            return
        if response.status_code == 200:
            token = response.json().get("result")
            if token:
                self.session.headers["X-CSRFToken"] = token
                return
        LOG.warning("CSRF-токен не получен (%s): %s", response.status_code, response.text[:200])

    # -------------------------------------------------------------------- запросы
    def request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        url = f"{self.base_url}{path}"
        response = self.session.request(method, url, timeout=REQUEST_TIMEOUT_SEC, **kwargs)
        if response.status_code == 401:
            LOG.warning("Токен истёк — повторный логин")
            self.login()
            response = self.session.request(method, url, timeout=REQUEST_TIMEOUT_SEC, **kwargs)
        if response.status_code == 400 and "CSRF" in response.text:
            LOG.warning("CSRF-токен устарел — обновляю и повторяю запрос")
            self.refresh_csrf_token()
            response = self.session.request(method, url, timeout=REQUEST_TIMEOUT_SEC, **kwargs)
        if response.status_code >= 400:
            LOG.error("%s %s -> %s: %s", method, path, response.status_code, response.text[:500])
        return response

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, payload: dict[str, Any] | None = None) -> requests.Response:
        return self.request("POST", path, json=payload or {})

    def put(self, path: str, payload: dict[str, Any]) -> requests.Response:
        return self.request("PUT", path, json=payload)

    def list_all(self, resource: str) -> list[dict[str, Any]]:
        """Постранично собрать все объекты ресурса."""
        items: list[dict[str, Any]] = []
        page = 0
        while True:
            params = {"q": json.dumps({"page": page, "page_size": 100})}
            response = self.get(f"/api/v1/{resource}/", params=params)
            if response.status_code != 200:
                raise SupersetError(f"Не удалось получить список {resource}: {response.text[:300]}")
            body = response.json()
            items.extend(body.get("result", []))
            if len(items) >= body.get("count", 0) or not body.get("result"):
                return items
            page += 1

    def current_user_id(self) -> int:
        response = self.get("/api/v1/me/")
        if response.status_code == 200:
            return int(response.json()["result"]["id"])
        LOG.warning("Не удалось определить id администратора, использую 1")
        return 1


# ---------------------------------------------------------------------------
# Хелперы для объектов
# ---------------------------------------------------------------------------
def clickhouse_uri() -> str:
    user = quote(CH_USER, safe="")
    password = quote(CH_PASSWORD, safe="")
    # В Superset 4.0 драйвер clickhouse-connect регистрируется как
    # clickhousedb+connect (схема clickhouse+connect не существует).
    return (
        f"clickhousedb+connect://{user}:{password}@{CH_HOST}:{CH_PORT}/{CH_DB}"
        f"?secure=false"
    )


def clickhouse_parameters() -> dict[str, Any]:
    """Параметры для dynamic_form: Superset сам собирает URI и хранит пароль.

    Со «sqlalchemy_form» Superset маскирует пароль в URI и при проверке
    подключения отправляет уже *****, из-за чего ClickHouse отвечает
    «Authentication failed». Через parameters пароль передаётся отдельным полем.
    """
    return {
        "host": CH_HOST,
        "port": int(CH_PORT),
        "database": CH_DB,
        "username": CH_USER,
        "password": CH_PASSWORD,
        "encryption": False,
    }


def ensure_database(client: SupersetClient) -> int:
    for item in client.list_all("database"):
        if item.get("database_name") == DB_NAME:
            LOG.info("Подключение уже существует: id=%s", item["id"])
            return int(item["id"])

    payload = {
        "database_name": DB_NAME,
        "engine": "clickhousedb",
        "configuration_method": "dynamic_form",
        "parameters": clickhouse_parameters(),
        "expose_in_sqllab": True,
        "allow_ctas": False,
        "allow_cvas": False,
        "allow_dml": False,
        "allow_run_async": False,
        "impersonate_user": False,
        "extra": json.dumps({"allows_virtual_table_explore": True, "metadata_params": {}}),
    }
    response = client.post("/api/v1/database/", payload)
    if response.status_code not in (200, 201):
        raise SupersetError(f"Не удалось создать подключение: {response.text[:300]}")
    db_id = int(response.json()["id"])
    LOG.info("Создано подключение к ClickHouse: id=%s", db_id)

    test = client.post(
        "/api/v1/database/test_connection",
        {
            "engine": "clickhousedb",
            "configuration_method": "dynamic_form",
            "parameters": clickhouse_parameters(),
        },
    )
    if test.status_code == 200:
        LOG.info("Проверка подключения ClickHouse: успешно")
    else:
        LOG.warning("Проверка подключения вернула %s: %s", test.status_code, test.text[:300])
    return db_id


DATASETS = ("sales", "sales_per_minute", "category_hourly", "products")


def ensure_datasets(client: SupersetClient, db_id: int) -> dict[str, int]:
    existing = client.list_all("dataset")
    by_table = {
        (item.get("table_name"), item.get("schema")): int(item["id"]) for item in existing
    }
    result: dict[str, int] = {}
    for table in DATASETS:
        key = (table, CH_DB)
        if key in by_table:
            result[table] = by_table[key]
            LOG.info("Датасет уже существует: %s.%s (id=%s)", CH_DB, table, by_table[key])
            continue
        response = client.post(
            "/api/v1/dataset/",
            {"database": db_id, "schema": CH_DB, "table_name": table},
        )
        if response.status_code not in (200, 201):
            # Разные версии Superset по-разному трактуют schema для ClickHouse:
            # пробуем создать датасет без явной схемы (база = схема).
            LOG.warning(
                "Не удалось создать датасет %s со схемой (%s), пробую без неё",
                table,
                response.text[:200],
            )
            response = client.post(
                "/api/v1/dataset/", {"database": db_id, "table_name": table}
            )
        if response.status_code not in (200, 201):
            raise SupersetError(
                f"Не удалось создать датасет {table}: {response.text[:300]}"
            )
        result[table] = int(response.json()["id"])
        LOG.info("Создан датасет %s.%s (id=%s)", CH_DB, table, result[table])

    for table, dataset_id in result.items():
        refresh = client.put(f"/api/v1/dataset/{dataset_id}/refresh", {})
        if refresh.status_code in (200, 201):
            LOG.info("Колонки датасета %s синхронизированы", table)
        else:
            LOG.warning("Не удалось обновить колонки %s: %s", table, refresh.text[:200])
    return result


def adhoc_metric(column: str, aggregate: str, label: str, col_type: str = "DECIMAL(12, 2)") -> dict:
    return {
        "expressionType": "SIMPLE",
        "column": {"column_name": column, "type": col_type, "id": column},
        "aggregate": aggregate,
        "label": label,
        "hasCustomLabel": True,
        "optionName": f"{aggregate.lower()}_{column}",
    }


def sql_metric(expression: str, label: str, option_name: str) -> dict:
    return {
        "expressionType": "SQL",
        "sqlExpression": expression,
        "label": label,
        "hasCustomLabel": True,
        "optionName": option_name,
    }


def sql_filter(expression: str) -> dict:
    """SQL-фильтр adhoc: отсечь неполные интервалы на «живых» графиках.

    Текущая минута/час в ClickHouse уже содержит частичные агрегаты (пока
    интервал не завершился, сумма меньше обычной), и на тайм-серии это
    выглядит как провал в правом краю графика. Фильтр оставляет только
    завершённые интервалы.
    """
    return {
        "clause": "WHERE",
        "expressionType": "SQL",
        "sqlExpression": expression,
    }


def chart_params(ds_id: int, viz_type: str, **extra: Any) -> dict:
    params = {
        "datasource": f"{ds_id}__table",
        "viz_type": viz_type,
        "adhoc_filters": [],
    }
    params.update(extra)
    return params


def build_chart_definitions(ds: dict[str, int]) -> list[dict[str, Any]]:
    revenue = adhoc_metric("revenue", "SUM", "Выручка, ₽")
    items = adhoc_metric("quantity", "SUM", "Количество")
    mv_revenue = sql_metric("sumMerge(revenue_state)", "Выручка (MV), ₽", "metric_mv_revenue")

    return [
        {
            "slice_name": "Выручка по минутам (из MV)",
            "viz_type": "echarts_timeseries_line",
            "datasource": "sales_per_minute",
            "description": "Скользящая динамика выручки. Источник — Materialized View sales_per_minute.",
            "params": chart_params(
                ds["sales_per_minute"],
                "echarts_timeseries_line",
                x_axis="minute",
                time_grain_sqla="PT1M",
                granularity_sqla="minute",
                metrics=[revenue],
                groupby=[],
                time_range=TIME_RANGE_12H,
                adhoc_filters=[sql_filter("minute < toStartOfMinute(now())")],
                row_limit=20000,
                y_axis_format="SMART_NUMBER",
                x_axis_title="Время",
                y_axis_title="Выручка, ₽",
                show_legend=False,
                rich_tooltip=True,
                markerEnabled=False,
            ),
        },
        {
            "slice_name": "Выручка по категориям (MV, AggregatingMergeTree)",
            "viz_type": "echarts_timeseries_bar",
            "datasource": "category_hourly",
            "description": "Часовые суммы из AggregatingMergeTree: sumMerge(revenue_state).",
            "params": chart_params(
                ds["category_hourly"],
                "echarts_timeseries_bar",
                x_axis="hour",
                time_grain_sqla="PT1H",
                granularity_sqla="hour",
                metrics=[mv_revenue],
                groupby=["category"],
                time_range=TIME_RANGE_12H,
                row_limit=10000,
                y_axis_format="SMART_NUMBER",
                x_axis_title="Час",
                y_axis_title="Выручка, ₽",
                show_legend=True,
                orientation="vertical",
            ),
        },
        {
            "slice_name": "Способы оплаты",
            "viz_type": "pie",
            "datasource": "sales",
            "description": "Доли способов оплаты за последние сутки.",
            "params": chart_params(
                ds["sales"],
                "pie",
                groupby=["payment_method"],
                metric=revenue,
                time_range=TIME_RANGE_24H,
                row_limit=10,
                donut=True,
                show_labels=True,
                labels_outside=True,
                label_type="key_percent",
                show_legend=True,
            ),
        },
        {
            "slice_name": "Топ-10 товаров по выручке",
            "viz_type": "table",
            "datasource": "sales",
            "description": "Агрегатная таблица топ-N товаров за сутки.",
            "params": chart_params(
                ds["sales"],
                "table",
                query_mode="aggregate",
                groupby=["product_name"],
                metrics=[revenue, items],
                time_range=TIME_RANGE_24H,
                row_limit=10,
                order_desc=True,
                timeseries_limit_metric=revenue,
                show_cell_bars=True,
                color_pn=True,
            ),
        },
        {
            "slice_name": "KPI: выручка за последний час (MV)",
            "viz_type": "big_number_total",
            "datasource": "category_hourly",
            "description": "Big Number на данных Materialized View — real-time KPI.",
            "params": chart_params(
                ds["category_hourly"],
                "big_number_total",
                # Без granularity_sqla Superset не строит WHERE по времени:
                # KPI показывал бы сумму за ВСЮ историю, а не за час.
                granularity_sqla="hour",
                metric=mv_revenue,
                time_range=TIME_RANGE_1H,
                subheader="выручка сети за последний час",
                y_axis_format="SMART_NUMBER",
            ),
        },
        {
            "slice_name": "Выручка по городам (MV)",
            "viz_type": "echarts_timeseries_bar",
            "datasource": "sales_per_minute",
            "description": "Сравнение городов по выручке за сутки (MV sales_per_minute).",
            "params": chart_params(
                ds["sales_per_minute"],
                "echarts_timeseries_bar",
                x_axis="minute",
                time_grain_sqla="PT1H",
                granularity_sqla="minute",
                metrics=[revenue],
                groupby=["city"],
                time_range=TIME_RANGE_24H,
                adhoc_filters=[sql_filter("minute < toStartOfHour(now())")],
                row_limit=10000,
                y_axis_format="SMART_NUMBER",
                show_legend=True,
            ),
        },
    ]


def ensure_charts(client: SupersetClient, ds: dict[str, int]) -> dict[str, int]:
    existing = {item["slice_name"]: int(item["id"]) for item in client.list_all("chart")}
    created: dict[str, int] = {}

    for definition in build_chart_definitions(ds):
        name = definition["slice_name"]
        payload = {
            "slice_name": name,
            "viz_type": definition["viz_type"],
            "datasource_id": ds[definition["datasource"]],
            "datasource_type": "table",
            "description": definition["description"],
            "params": json.dumps(definition["params"], ensure_ascii=False),
        }
        if name in existing:
            chart_id = existing[name]
            # Параметры существующей визуализации тоже приводим к эталонным:
            # иначе исправления (например, живой time_range) не доедут до уже
            # созданных чартов, и они останутся пустыми.
            response = client.put(f"/api/v1/chart/{chart_id}", payload)
            if response.status_code not in (200, 201):
                LOG.error(
                    "Визуализация «%s» (id=%s) не обновлена: %s",
                    name,
                    chart_id,
                    response.text[:400],
                )
                continue
            created[name] = chart_id
            LOG.info("Визуализация обновлена: «%s» (id=%s)", name, chart_id)
            continue
        response = client.post("/api/v1/chart/", payload)
        if response.status_code not in (200, 201):
            LOG.error("Визуализация «%s» не создана: %s", name, response.text[:400])
            continue
        created[name] = int(response.json()["id"])
        LOG.info("Создана визуализация «%s» (id=%s)", name, created[name])
    return created


# ---------------------------------------------------------------------------
# Дашборд
# ---------------------------------------------------------------------------
def _chart_component(chart_id: int, name: str, width: int, height: int, parents: list[str]) -> dict:
    return {
        "type": "CHART",
        "id": f"CHART-{chart_id}",
        "children": [],
        "parents": parents,
        "meta": {
            "chartId": chart_id,
            "sliceName": name,
            "uuid": str(uuid.uuid4()),
            "width": width,
            "height": height,
            "sliceNameOverride": name,
        },
    }


def build_position(charts: dict[str, int]) -> dict[str, Any]:
    """Раскладка 3 ряда: KPI+ряд, категории+оплата, топ-N."""
    rows: list[list[tuple[int, str, int, int]]] = [
        [
            (charts["Выручка по минутам (из MV)"], "Выручка по минутам (из MV)", 8, 50),
            (charts["KPI: выручка за последний час (MV)"], "KPI: выручка за последний час (MV)", 4, 50),
        ],
        [
            (charts["Выручка по категориям (MV, AggregatingMergeTree)"],
             "Выручка по категориям (MV, AggregatingMergeTree)", 7, 50),
            (charts["Способы оплаты"], "Способы оплаты", 5, 50),
        ],
        [
            (charts["Топ-10 товаров по выручке"], "Топ-10 товаров по выручке", 7, 56),
            (charts["Выручка по городам (MV)"], "Выручка по городам (MV)", 5, 56),
        ],
    ]

    position: dict[str, Any] = {
        "DASHBOARD_VERSION_KEY": "v2",
        "ROOT_ID": {
            "type": "ROOT",
            "id": "ROOT_ID",
            "children": ["GRID_ID"],
            "meta": {},
        },
        "GRID_ID": {
            "type": "GRID",
            "id": "GRID_ID",
            "children": [f"ROW-{index + 1}" for index in range(len(rows))],
            "parents": ["ROOT_ID"],
            "meta": {},
        },
        "HEADER_ID": {
            "type": "HEADER",
            "id": "HEADER_ID",
            "meta": {"text": DASHBOARD_TITLE},
        },
    }

    for index, row in enumerate(rows, start=1):
        row_id = f"ROW-{index}"
        position[row_id] = {
            "type": "ROW",
            "id": row_id,
            "children": [f"CHART-{chart_id}" for chart_id, _, _, _ in row],
            "parents": ["ROOT_ID", "GRID_ID"],
            "meta": {"background": "BACKGROUND_TRANSPARENT"},
        }
        for chart_id, name, width, height in row:
            position[f"CHART-{chart_id}"] = _chart_component(
                chart_id, name, width, height, ["ROOT_ID", "GRID_ID", row_id]
            )
    return position


def build_json_metadata(ds: dict[str, int]) -> dict[str, Any]:
    event_datasets = [
        {"datasetId": ds["sales"]},
        {"datasetId": ds["sales_per_minute"]},
        {"datasetId": ds["category_hourly"]},
    ]
    return {
        "native_filter_configuration": [
            {
                "id": "NATIVE_FILTER-time_range",
                "name": "Период",
                "filterType": "filter_time",
                "type": "NATIVE_FILTER",
                "targets": event_datasets,
                "defaultValue": TIME_RANGE_6H,
                "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
                "controlValues": {"enableEmptyFilter": False},
                "cascadeParentIds": [],
                "description": "Ограничение всех графиков по времени",
            },
            {
                "id": "NATIVE_FILTER-category",
                "name": "Категория",
                "filterType": "filter_select",
                "type": "NATIVE_FILTER",
                "targets": [
                    {"datasetId": ds["sales"], "column": {"name": "category"}},
                    {"datasetId": ds["sales_per_minute"], "column": {"name": "category"}},
                    {"datasetId": ds["category_hourly"], "column": {"name": "category"}},
                ],
                "defaultDataMask": {"filterState": {"value": None, "selectedValues": []}},
                "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
                "controlValues": {
                    "enableEmptyFilter": False,
                    "multiSelect": True,
                    "selectFirstItem": False,
                    "inverseSelection": False,
                    "searchAllOptions": False,
                },
                "cascadeParentIds": [],
                "description": "Фильтр по товарной категории",
            },
        ],
        "cross_filters_enabled": False,
        "expanded_slices": {},
        "refresh_frequency": 60,
        "color_scheme": "supersetColors",
        "label_colors": {},
    }


def ensure_dashboard(
    client: SupersetClient, charts: dict[str, int], ds: dict[str, int]
) -> int:
    existing = {item["dashboard_title"]: int(item["id"]) for item in client.list_all("dashboard")}
    required = {
        "Выручка по минутам (из MV)",
        "KPI: выручка за последний час (MV)",
        "Выручка по категориям (MV, AggregatingMergeTree)",
        "Способы оплаты",
        "Топ-10 товаров по выручке",
        "Выручка по городам (MV)",
    }
    missing = required - set(charts)
    if missing:
        raise SupersetError(f"не созданы визуализации: {', '.join(sorted(missing))}")
    position = build_position(charts)
    metadata = build_json_metadata(ds)

    if DASHBOARD_TITLE in existing:
        dashboard_id = existing[DASHBOARD_TITLE]
        response = client.put(
            f"/api/v1/dashboard/{dashboard_id}",
            {
                # API Superset принимает position_json и json_metadata строками JSON
                "position_json": json.dumps(position, ensure_ascii=False),
                "json_metadata": json.dumps(metadata, ensure_ascii=False),
                "published": True,
            },
        )
        if response.status_code not in (200, 201):
            raise SupersetError(f"Дашборд не обновлён: {response.text[:400]}")
        LOG.info("Дашборд обновлён: id=%s", dashboard_id)
    else:
        payload = {
            "dashboard_title": DASHBOARD_TITLE,
            "slug": DASHBOARD_SLUG,
            "published": True,
            "position_json": json.dumps(position, ensure_ascii=False),
            "json_metadata": json.dumps(metadata, ensure_ascii=False),
        }
        response = client.post("/api/v1/dashboard/", payload)
        if response.status_code not in (200, 201):
            raise SupersetError(f"Дашборд не создан: {response.text[:400]}")
        dashboard_id = int(response.json()["id"])
        LOG.info("Создан дашборд: id=%s", dashboard_id)

    for name, chart_id in charts.items():
        attach = client.put(f"/api/v1/chart/{chart_id}", {"dashboards": [dashboard_id]})
        if attach.status_code not in (200, 201):
            LOG.warning("Не удалось привязать «%s» к дашборду: %s", name, attach.text[:200])
    return dashboard_id


def verify(client: SupersetClient, dashboard_id: int, charts: dict[str, int]) -> None:
    response = client.get(f"/api/v1/dashboard/{dashboard_id}")
    if response.status_code != 200:
        LOG.error("Дашборд %s не читается: %s", dashboard_id, response.text[:200])
        return
    body = response.json()["result"]
    metadata = body.get("json_metadata") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except json.JSONDecodeError:
            metadata = {}
    filters = metadata.get("native_filter_configuration", [])
    LOG.info(
        "Итог: дашборд «%s» (id=%s), визуализаций %d, фильтров %d",
        body.get("dashboard_title"),
        dashboard_id,
        len(charts),
        len(filters),
    )
    LOG.info("URL: %s/superset/dashboard/%s/", SUPERSET_URL, DASHBOARD_SLUG)


def main() -> int:
    LOG.info("Подключение к ClickHouse: %s@%s:%s/%s", CH_USER, CH_HOST, CH_PORT, CH_DB)
    client = SupersetClient(SUPERSET_URL, ADMIN_USER, ADMIN_PASSWORD)
    client.wait_for_health()
    client.login()

    db_id = ensure_database(client)
    ds = ensure_datasets(client, db_id)
    charts = ensure_charts(client, ds)
    if not charts:
        raise SupersetError("Не создано ни одной визуализации")
    dashboard_id = ensure_dashboard(client, charts, ds)
    verify(client, dashboard_id, charts)
    LOG.info("Инициализация Superset завершена")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SupersetError as exc:
        LOG.error("Ошибка инициализации: %s", exc)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001 - в логе нужен понятный текст, а не только трейс
        LOG.exception("Непредвиденная ошибка инициализации: %s", exc)
        sys.exit(1)
