"""Deterministic DuckDB warehouse used to execute queries and prove repairs.

This is an execution sample, not a copy of production. The contract declares the
production row counts that cost estimates are based on; this file builds a small
warehouse with the same schema and the same shapes, so that a query with a
fan-out defect returns a visibly wrong number here too.

Shapes that matter for the demonstrations:
  * orders carry 1 to 6 item lines, so joining fct_order_items multiplies them
  * about a third of orders are paid in two or three instalments
  * about a fifth of orders ship in more than one parcel
  * 15 percent of orders are cancelled or returned, so a missing status filter
    moves the number by a measurable amount
  * 1.5 percent of orders are load-test rows
  * order_ts carries a time of day, so BETWEEN on dates drops the last day
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

REGIONS = ["AMER", "EMEA", "APAC"]
REGION_P = [0.48, 0.33, 0.19]
COUNTRIES = {
    "AMER": ["United States", "Canada", "Mexico", "Brazil"],
    "EMEA": ["United Kingdom", "Germany", "France", "Spain"],
    "APAC": ["Japan", "Australia", "India", "Singapore"],
}
SEGMENTS = ["enterprise", "mid_market", "smb"]
SEGMENT_P = [0.14, 0.31, 0.55]
CHANNELS = ["retail", "online", "partner"]
CHANNEL_P = [0.34, 0.55, 0.11]
STATUSES = ["completed", "shipped", "pending", "cancelled", "returned"]
STATUS_P = [0.62, 0.16, 0.07, 0.10, 0.05]
CATEGORIES = ["Apparel", "Electronics", "Home", "Grocery", "Outdoor", "Beauty"]
BRANDS = ["Northwind", "Acme", "Cobalt", "Harbor", "Lumen", "Verdant", "Atlas"]
METHODS = ["card", "wallet", "transfer", "gift_card"]
METHOD_P = [0.63, 0.21, 0.11, 0.05]
PAY_STATUS = ["captured", "failed", "refunded"]
PAY_STATUS_P = [0.90, 0.06, 0.04]
CARRIERS = ["Ambit", "Rapidus", "PostNord", "Volo"]
EVENT_TYPES = ["page_view", "add_to_cart", "checkout_start", "purchase"]
EVENT_P = [0.72, 0.15, 0.09, 0.04]
ROLE_TITLES = ["Store Manager", "Sales Associate", "Stock Clerk", "Regional Lead"]

START_DATE = date(2023, 1, 1)
DAYS = 730


def _dates(rng: np.random.Generator, n: int) -> np.ndarray:
    """Order day offsets with a weekly cycle and a mild upward trend."""
    base = rng.integers(0, DAYS, size=n)
    weekday = base % 7
    keep = rng.random(n) > np.where(weekday >= 5, 0.35, 0.0)
    base = np.where(keep, base, rng.integers(0, DAYS, size=n))
    trend = (rng.random(n) < (base / DAYS) * 0.25).astype(int) * rng.integers(0, DAYS, size=n)
    return np.where(trend > 0, np.maximum(base, trend), base)


def build_dataframes(orders: int, seed: int) -> dict[str, pd.DataFrame]:
    """Generate every table as a pandas DataFrame. Pure, no I/O."""
    rng = np.random.default_rng(seed)

    n_customers = max(200, orders // 8)
    n_products = max(50, orders // 25)
    n_stores = 176

    # -- dim_customer -------------------------------------------------------
    cust_region = rng.choice(REGIONS, size=n_customers, p=REGION_P)
    cust_country = np.array([rng.choice(COUNTRIES[r]) for r in cust_region])
    customers = pd.DataFrame(
        {
            "customer_id": np.arange(1, n_customers + 1, dtype="int64"),
            "customer_name": [f"Customer {i:06d}" for i in range(1, n_customers + 1)],
            "email": [f"user{i:06d}@example.invalid" for i in range(1, n_customers + 1)],
            "phone": [f"+1-555-{i % 10000:04d}" for i in range(1, n_customers + 1)],
            "region": cust_region,
            "country": cust_country,
            "segment": rng.choice(SEGMENTS, size=n_customers, p=SEGMENT_P),
            "signup_date": [START_DATE - timedelta(days=int(d)) for d in rng.integers(0, 1400, n_customers)],
            "is_internal": rng.random(n_customers) < 0.02,
        }
    )

    # -- dim_product --------------------------------------------------------
    unit_cost = np.round(rng.gamma(shape=2.2, scale=9.0, size=n_products) + 2.0, 2)
    products = pd.DataFrame(
        {
            "product_id": np.arange(1, n_products + 1, dtype="int64"),
            "product_name": [f"Product {i:05d}" for i in range(1, n_products + 1)],
            "category": rng.choice(CATEGORIES, size=n_products),
            "subcategory": [f"Sub {i % 17:02d}" for i in range(n_products)],
            "brand": rng.choice(BRANDS, size=n_products),
            "unit_cost": unit_cost,
            "list_price": np.round(unit_cost * rng.uniform(1.35, 2.4, size=n_products), 2),
        }
    )

    # -- dim_store ----------------------------------------------------------
    store_region = rng.choice(REGIONS, size=n_stores, p=REGION_P)
    stores = pd.DataFrame(
        {
            "store_id": np.arange(1, n_stores + 1, dtype="int64"),
            "store_name": [f"Store {i:03d}" for i in range(1, n_stores + 1)],
            "region": store_region,
            "country": [rng.choice(COUNTRIES[r]) for r in store_region],
            "channel": rng.choice(CHANNELS, size=n_stores, p=CHANNEL_P),
        }
    )

    # -- dim_date -----------------------------------------------------------
    spine = pd.date_range(date(2022, 1, 1), periods=1461, freq="D")
    dates_df = pd.DataFrame(
        {
            "date_day": spine.date,
            "year": spine.year,
            "quarter": spine.quarter,
            "month": spine.month,
            "day_of_week": spine.dayofweek,
            "is_weekend": spine.dayofweek >= 5,
        }
    )

    # -- dim_employee -------------------------------------------------------
    n_emp = 4200 if orders >= 40000 else max(200, orders // 10)
    employees = pd.DataFrame(
        {
            "employee_id": np.arange(1, n_emp + 1, dtype="int64"),
            "employee_name": [f"Employee {i:05d}" for i in range(1, n_emp + 1)],
            "store_id": rng.integers(1, n_stores + 1, size=n_emp),
            "role_title": rng.choice(ROLE_TITLES, size=n_emp),
            "salary_usd": np.round(rng.normal(58000, 14000, size=n_emp).clip(28000, 190000), 2),
            "ssn_last4": [f"{rng.integers(0, 10000):04d}" for _ in range(n_emp)],
            "hire_date": [START_DATE - timedelta(days=int(d)) for d in rng.integers(30, 3000, n_emp)],
        }
    )

    # -- fct_orders ---------------------------------------------------------
    day_offset = _dates(rng, orders)
    seconds = rng.integers(0, 86400, size=orders)
    order_ts = pd.to_datetime(pd.Series([START_DATE] * orders)) + pd.to_timedelta(
        day_offset.astype("int64") * 86400 + seconds.astype("int64"), unit="s"
    )
    gross = np.round(rng.gamma(shape=2.0, scale=62.0, size=orders) + 8.0, 2)
    discount = np.round(gross * np.where(rng.random(orders) < 0.42, rng.uniform(0.03, 0.30, orders), 0.0), 2)
    orders_df = pd.DataFrame(
        {
            "order_id": np.arange(1, orders + 1, dtype="int64"),
            "order_ts": order_ts,
            "order_date": order_ts.dt.date,
            "customer_id": rng.integers(1, n_customers + 1, size=orders),
            "store_id": rng.integers(1, n_stores + 1, size=orders),
            "channel": rng.choice(CHANNELS, size=orders, p=CHANNEL_P),
            "status": rng.choice(STATUSES, size=orders, p=STATUS_P),
            "currency": "USD",
            "gross_amount": gross,
            "discount_amount": discount,
            "tax_amount": np.round(gross * 0.08, 2),
            "is_test": rng.random(orders) < 0.015,
        }
    )

    # -- fct_order_items: 1 to 6 lines per order ----------------------------
    lines_per_order = rng.choice([1, 2, 3, 4, 5, 6], size=orders, p=[0.18, 0.24, 0.22, 0.17, 0.12, 0.07])
    item_order_id = np.repeat(orders_df["order_id"].to_numpy(), lines_per_order)
    n_items = int(lines_per_order.sum())
    qty = rng.choice([1, 2, 3, 4, 8], size=n_items, p=[0.55, 0.24, 0.11, 0.07, 0.03])
    price = np.round(rng.gamma(shape=2.0, scale=14.0, size=n_items) + 3.0, 2)
    line_amount = np.round(qty * price, 2)
    items_df = pd.DataFrame(
        {
            "order_item_id": np.arange(1, n_items + 1, dtype="int64"),
            "order_id": item_order_id,
            "product_id": rng.integers(1, n_products + 1, size=n_items),
            "quantity": qty,
            "unit_price": price,
            "line_amount": line_amount,
            "line_discount": np.round(line_amount * np.where(rng.random(n_items) < 0.3, 0.1, 0.0), 2),
        }
    )

    # -- fct_payments: instalments -----------------------------------------
    pays_per_order = rng.choice([1, 2, 3], size=orders, p=[0.68, 0.24, 0.08])
    pay_order_id = np.repeat(orders_df["order_id"].to_numpy(), pays_per_order)
    n_pay = int(pays_per_order.sum())
    order_total = (orders_df["gross_amount"] - orders_df["discount_amount"]).to_numpy()
    share = np.repeat(order_total, pays_per_order) / np.repeat(pays_per_order, pays_per_order)
    pay_offset = np.repeat(day_offset, pays_per_order) + rng.integers(0, 3, size=n_pay)
    pay_ts = pd.to_datetime(pd.Series([START_DATE] * n_pay)) + pd.to_timedelta(
        pay_offset.astype("int64") * 86400 + rng.integers(0, 86400, n_pay).astype("int64"), unit="s"
    )
    payments_df = pd.DataFrame(
        {
            "payment_id": np.arange(1, n_pay + 1, dtype="int64"),
            "order_id": pay_order_id,
            "payment_ts": pay_ts,
            "payment_date": pay_ts.dt.date,
            "method": rng.choice(METHODS, size=n_pay, p=METHOD_P),
            "amount": np.round(share, 2),
            "payment_status": rng.choice(PAY_STATUS, size=n_pay, p=PAY_STATUS_P),
        }
    )

    # -- fct_shipments: split parcels --------------------------------------
    ships_per_order = rng.choice([0, 1, 2, 3], size=orders, p=[0.10, 0.71, 0.15, 0.04])
    ship_order_id = np.repeat(orders_df["order_id"].to_numpy(), ships_per_order)
    n_ship = int(ships_per_order.sum())
    ship_offset = np.repeat(day_offset, ships_per_order) + rng.integers(1, 6, size=n_ship)
    ship_ts = pd.to_datetime(pd.Series([START_DATE] * n_ship)) + pd.to_timedelta(
        ship_offset.astype("int64") * 86400 + rng.integers(0, 86400, n_ship).astype("int64"), unit="s"
    )
    shipments_df = pd.DataFrame(
        {
            "shipment_id": np.arange(1, n_ship + 1, dtype="int64"),
            "order_id": ship_order_id,
            "shipped_ts": ship_ts,
            "shipped_date": ship_ts.dt.date,
            "carrier": rng.choice(CARRIERS, size=n_ship),
            "ship_cost": np.round(rng.gamma(2.0, 3.2, size=n_ship) + 1.5, 2),
        }
    )

    # -- fct_web_events -----------------------------------------------------
    n_events = orders * 6
    ev_offset = rng.integers(0, DAYS, size=n_events)
    ev_ts = pd.to_datetime(pd.Series([START_DATE] * n_events)) + pd.to_timedelta(
        ev_offset.astype("int64") * 86400 + rng.integers(0, 86400, n_events).astype("int64"), unit="s"
    )
    anon = rng.random(n_events) < 0.38
    events_df = pd.DataFrame(
        {
            "event_id": np.arange(1, n_events + 1, dtype="int64"),
            "event_ts": ev_ts,
            "event_date": ev_ts.dt.date,
            "session_id": [f"s{v:012d}" for v in rng.integers(0, 10**9, size=n_events)],
            "customer_id": np.where(anon, np.nan, rng.integers(1, n_customers + 1, size=n_events)),
            "event_type": rng.choice(EVENT_TYPES, size=n_events, p=EVENT_P),
            "page_path": [f"/p/{v % 400:03d}" for v in rng.integers(0, 10**6, size=n_events)],
            "ip_address": [f"10.{v % 256}.{(v // 256) % 256}.{(v // 65536) % 256}" for v in rng.integers(0, 10**7, n_events)],
        }
    )

    return {
        "dim_customer": customers,
        "dim_product": products,
        "dim_store": stores,
        "dim_date": dates_df,
        "dim_employee": employees,
        "fct_orders": orders_df,
        "fct_order_items": items_df,
        "fct_payments": payments_df,
        "fct_shipments": shipments_df,
        "fct_web_events": events_df,
    }


def seed_warehouse(db_path: Path, orders: int, seed: int) -> dict[str, int]:
    """Create the DuckDB file and return row counts per table."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    frames = build_dataframes(orders=orders, seed=seed)
    counts: dict[str, int] = {}
    con = duckdb.connect(str(db_path))
    try:
        for name, frame in frames.items():
            con.register("_stage", frame)
            con.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM _stage")
            con.unregister("_stage")
            counts[name] = int(con.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
    finally:
        con.close()
    return counts
