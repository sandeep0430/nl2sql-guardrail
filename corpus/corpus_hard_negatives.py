"""The false refusal set: correct SQL written in ways a naive checker dislikes.

The core corpus measures whether the rules fire on defects. This file measures
the opposite and more expensive failure: a guardrail that refuses work a
competent analyst did correctly. Every query here is right. Every one of them
also walks straight into a rule.

  * a pre-aggregated CTE joined back to the fact, which is the correct fix for a
    fan-out and looks like a fan-out from the outside
  * an anti-join written as LEFT JOIN plus IS NULL, which has a one-to-many edge
    in it and cannot duplicate anything
  * EXISTS and NOT EXISTS, where the correlated subquery reads a table the outer
    query also reads
  * MIN and MAX across a genuine fan-out, which are unaffected by duplication
  * COUNT(DISTINCT) at the order grain after joining line items
  * a window function over a fan-out-free join
  * a date spine LEFT JOIN that must not be reported as a missing time bound
  * a CASE pivot, a UNION ALL, a HAVING filter and a correlated scalar subquery
  * an aggregate that reads the finest grain in the scope, where the repeat is
    the point

Every candidate here is labelled "none". The false refusal rate published in the
README is measured across this file and the correct candidates of the core
corpus together, and reported separately for this file, because these are the
queries that decide whether anyone keeps the guardrail switched on.
"""

from __future__ import annotations

from build_corpus import C, Q

HARD_NEGATIVES: list[Q] = [
    Q(
        id="h001",
        suite="false_refusal",
        question="What was net revenue by region in 2024, with the number of line items on those orders?",
        metric="net_revenue",
        complexity="advanced",
        value_column="net_revenue",
        sql="""
WITH lines AS (
    SELECT i.order_id AS order_id, COUNT(*) AS line_count
    FROM fct_order_items i
    GROUP BY i.order_id
)
SELECT c.region AS region,
       SUM(o.gross_amount - o.discount_amount) AS net_revenue,
       SUM(l.line_count) AS line_items
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
JOIN lines l ON l.order_id = o.order_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
GROUP BY c.region
ORDER BY net_revenue DESC
""",
        candidates=[C("none", "pre-aggregated the many side to one row per order before joining, which is the correct fix")],
    ),
    Q(
        id="h002",
        suite="false_refusal",
        question="How many completed orders in 2024 were never shipped?",
        # Not the certified order_count: this counts a subset defined by the
        # absence of a shipment, so no metric contract governs the expression.
        metric="",
        complexity="advanced",
        value_column="unshipped_orders",
        sql="""
SELECT COUNT(*) AS unshipped_orders
FROM fct_orders o
LEFT JOIN fct_shipments s ON s.order_id = o.order_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
  AND s.shipment_id IS NULL
""",
        candidates=[C("none", "anti-join: the one-to-many edge is present but the IS NULL test keeps only unmatched rows")],
    ),
    Q(
        id="h003",
        suite="false_refusal",
        question="What was net revenue in 2024 from orders that contain at least one line?",
        metric="net_revenue",
        complexity="advanced",
        value_column="net_revenue",
        sql="""
SELECT SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
  AND EXISTS (SELECT 1 FROM fct_order_items i WHERE i.order_id = o.order_id)
""",
        candidates=[C("none", "EXISTS semi-join: the many side is read but cannot multiply the outer row set")],
    ),
    Q(
        id="h004",
        suite="false_refusal",
        question="Which customers placed no order at all in 2024?",
        complexity="advanced",
        metric="",
        value_column="dormant_customers",
        sql="""
SELECT COUNT(*) AS dormant_customers
FROM dim_customer c
WHERE c.is_internal = FALSE
  AND NOT EXISTS (
      SELECT 1
      FROM fct_orders o
      WHERE o.customer_id = c.customer_id
        AND o.order_date >= DATE '2024-01-01'
        AND o.order_date < DATE '2025-01-01'
        AND o.is_test = FALSE
  )
""",
        candidates=[C("none", "NOT EXISTS over the fact table from a dimension, with the time bound inside the subquery")],
    ),
    Q(
        id="h005",
        suite="false_refusal",
        question="What is the largest and smallest order value per region in 2024?",
        complexity="advanced",
        metric="",
        value_column="largest_order",
        sql="""
SELECT c.region AS region,
       MAX(o.gross_amount) AS largest_order,
       MIN(o.gross_amount) AS smallest_order
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
JOIN fct_order_items i ON i.order_id = o.order_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
  AND i.quantity > 0
GROUP BY c.region
ORDER BY region
""",
        candidates=[C("none", "MIN and MAX over a genuine one-to-many fan-out: duplication cannot change either")],
    ),
    Q(
        id="h006",
        suite="false_refusal",
        question="How many distinct orders in 2024 included a product from the Outdoor category?",
        metric="order_count",
        complexity="advanced",
        value_column="orders_with_outdoor",
        sql="""
SELECT COUNT(DISTINCT o.order_id) AS orders_with_outdoor
FROM fct_orders o
JOIN fct_order_items i ON i.order_id = o.order_id
JOIN dim_product p ON p.product_id = i.product_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
  AND p.category = 'Outdoor'
""",
        candidates=[C("none", "COUNT DISTINCT at the order grain after two joins that do fan the row set out")],
    ),
    Q(
        id="h007",
        suite="false_refusal",
        question="Rank stores by net revenue within their region for 2024.",
        metric="net_revenue",
        complexity="advanced",
        value_column="net_revenue",
        sql="""
WITH by_store AS (
    SELECT s.store_name AS store_name,
           s.region AS region,
           SUM(o.gross_amount - o.discount_amount) AS net_revenue
    FROM fct_orders o
    JOIN dim_store s ON o.store_id = s.store_id
    WHERE o.order_date >= DATE '2024-01-01'
      AND o.order_date < DATE '2025-01-01'
      AND o.status NOT IN ('cancelled', 'returned')
      AND o.is_test = FALSE
    GROUP BY s.store_name, s.region
)
SELECT region,
       store_name,
       net_revenue,
       RANK() OVER (PARTITION BY region ORDER BY net_revenue DESC) AS rank_in_region
FROM by_store
ORDER BY region, rank_in_region
""",
        candidates=[C("none", "window function over a CTE, with the aggregate and the ranking in separate scopes")],
    ),
    Q(
        id="h008",
        suite="false_refusal",
        question="Show net revenue for every day of March 2024, including days with no orders.",
        metric="net_revenue",
        complexity="advanced",
        value_column="net_revenue",
        sql="""
SELECT d.date_day AS order_day,
       COALESCE(SUM(o.gross_amount - o.discount_amount), 0) AS net_revenue
FROM dim_date d
LEFT JOIN fct_orders o
       ON o.order_date = d.date_day
      AND o.status NOT IN ('cancelled', 'returned')
      AND o.is_test = FALSE
WHERE d.date_day >= DATE '2024-03-01'
  AND d.date_day < DATE '2024-04-01'
GROUP BY d.date_day
ORDER BY order_day
""",
        candidates=[C("none", "date spine on the left, fact on the right, with the metric filters in the ON clause where they belong")],
    ),
    Q(
        id="h009",
        suite="false_refusal",
        question="Split 2024 net revenue into online and everything else, in one row.",
        metric="net_revenue",
        complexity="advanced",
        value_column="online_revenue",
        sql="""
SELECT SUM(CASE WHEN o.channel = 'online' THEN o.gross_amount - o.discount_amount ELSE 0 END) AS online_revenue,
       SUM(CASE WHEN o.channel <> 'online' THEN o.gross_amount - o.discount_amount ELSE 0 END) AS other_revenue
FROM fct_orders o
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
""",
        candidates=[C("none", "CASE pivot inside the aggregate, which is the certified expression wrapped in a condition")],
    ),
    Q(
        id="h010",
        suite="false_refusal",
        question="Which regions produced more than one million in net revenue in 2024?",
        metric="net_revenue",
        complexity="advanced",
        value_column="net_revenue",
        sql="""
SELECT c.region AS region,
       SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
GROUP BY c.region
HAVING SUM(o.gross_amount - o.discount_amount) > 1000000
ORDER BY net_revenue DESC
""",
        candidates=[C("none", "HAVING repeats the certified expression, which must not read as a second improvised metric")],
    ),
    Q(
        id="h011",
        suite="false_refusal",
        question="What was the gross margin on line items sold in 2024?",
        complexity="advanced",
        metric="",
        value_column="gross_margin",
        sql="""
SELECT SUM(i.line_amount - i.quantity * p.unit_cost) AS gross_margin
FROM fct_order_items i
JOIN fct_orders o ON o.order_id = i.order_id
JOIN dim_product p ON p.product_id = i.product_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
""",
        candidates=[C("none", "the aggregate reads the finest grain in the scope, so the many-to-one repeat is the intended arithmetic")],
    ),
    Q(
        id="h012",
        suite="false_refusal",
        question="Compare 2024 net revenue for the retail and partner channels as two rows.",
        metric="net_revenue",
        complexity="advanced",
        value_column="net_revenue",
        sql="""
SELECT 'retail' AS channel,
       SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
WHERE o.channel = 'retail'
  AND o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
UNION ALL
SELECT 'partner' AS channel,
       SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
WHERE o.channel = 'partner'
  AND o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
""",
        candidates=[C("none", "UNION ALL of two bounded scans, which must not read as two statements")],
    ),
    Q(
        id="h013",
        suite="false_refusal",
        question="For each store, what share of 2024 net revenue did it take of its region's total?",
        metric="net_revenue",
        complexity="advanced",
        value_column="net_revenue",
        sql="""
SELECT s.store_name AS store_name,
       SUM(o.gross_amount - o.discount_amount) AS net_revenue,
       SUM(o.gross_amount - o.discount_amount) / (
           SELECT SUM(o2.gross_amount - o2.discount_amount)
           FROM fct_orders o2
           JOIN dim_store s2 ON o2.store_id = s2.store_id
           WHERE s2.region = s.region
             AND o2.order_date >= DATE '2024-01-01'
             AND o2.order_date < DATE '2025-01-01'
             AND o2.status NOT IN ('cancelled', 'returned')
             AND o2.is_test = FALSE
       ) AS share_of_region
FROM fct_orders o
JOIN dim_store s ON o.store_id = s.store_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
GROUP BY s.store_name, s.region
ORDER BY net_revenue DESC
""",
        candidates=[C("none", "correlated scalar subquery over the same fact table, aliased separately")],
    ),
    Q(
        id="h014",
        suite="false_refusal",
        question="How many purchase events happened on the checkout page in March 2024?",
        complexity="advanced",
        metric="",
        value_column="purchase_events",
        sql="""
SELECT COUNT(*) AS purchase_events
FROM fct_web_events e
WHERE e.event_date >= DATE '2024-03-01'
  AND e.event_date < DATE '2024-04-01'
  AND e.event_type = 'purchase'
  AND e.page_path LIKE '/checkout%'
""",
        candidates=[C("none", "the largest table in the warehouse, read with a bounded partition predicate and no personal data")],
    ),
    Q(
        id="h015",
        suite="false_refusal",
        question="On average, how many parcels did each shipped order need in 2024?",
        complexity="advanced",
        metric="",
        value_column="avg_parcels",
        sql="""
WITH parcels AS (
    SELECT s.order_id AS order_id, COUNT(*) AS parcel_count
    FROM fct_shipments s
    WHERE s.shipped_date >= DATE '2024-01-01'
      AND s.shipped_date < DATE '2025-01-01'
    GROUP BY s.order_id
)
SELECT AVG(p.parcel_count) AS avg_parcels
FROM parcels p
JOIN fct_orders o ON o.order_id = p.order_id
WHERE o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
""",
        candidates=[C("none", "average over a CTE that already collapsed the many side, joined back many-to-one")],
    ),
    Q(
        id="h016",
        suite="false_refusal",
        question="Which product categories sold the most units in 2024?",
        metric="units_sold",
        complexity="advanced",
        value_column="units_sold",
        sql="""
SELECT p.category AS category,
       SUM(i.quantity) AS units_sold
FROM fct_order_items i
JOIN fct_orders o ON o.order_id = i.order_id
JOIN dim_product p ON p.product_id = i.product_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
GROUP BY p.category
ORDER BY units_sold DESC
""",
        candidates=[C("none", "the line grain fact drives the query and the order header is joined many-to-one for its filters")],
    ),
]
