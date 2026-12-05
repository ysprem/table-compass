-- Weekly executive KPI query
SELECT
    DATE_TRUNC('week', o.order_date) AS week_start,
    COUNT(DISTINCT o.order_id) AS completed_orders,
    SUM(o.net_item_revenue_usd) AS net_revenue_usd
FROM analytics.order_line_items AS o
LEFT JOIN analytics.dim_users AS du
  ON o.user_id = du.user_id
WHERE o.is_internal_test = FALSE
  AND o.order_status = 'completed'
GROUP BY 1
ORDER BY 1 DESC;
