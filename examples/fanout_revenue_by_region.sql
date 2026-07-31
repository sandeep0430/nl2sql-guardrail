-- Generated for: "What was net revenue by region in Q1 2024?"
-- The model joined the item table to reach line level data, then summed the
-- order header amount. The query runs and returns a number three times too big.
SELECT c.region AS region,
       SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
JOIN fct_order_items i ON i.order_id = o.order_id
WHERE o.order_date >= DATE '2024-01-01'
  AND o.order_date < DATE '2024-04-01'
  AND o.status NOT IN ('cancelled', 'returned')
  AND o.is_test = FALSE
GROUP BY c.region
ORDER BY net_revenue DESC
