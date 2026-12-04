-- Order-level AOV requires deduplicating order_line_items to 1 row per order_id
WITH dedup_orders AS (
    SELECT
        oli.order_id,
        oli.user_id,
        oli.order_date,
        oli.order_total_usd
    FROM order_line_items AS oli
    WHERE oli.is_internal_test = FALSE
      AND oli.order_status = 'completed'
    QUALIFY ROW_NUMBER() OVER (PARTITION BY oli.order_id ORDER BY oli.line_item_id) = 1
)
SELECT
    u.country,
    AVG(d.order_total_usd) AS avg_order_value_usd
FROM dedup_orders AS d
JOIN dim_users AS u
  ON d.user_id = u.user_id
GROUP BY 1;
