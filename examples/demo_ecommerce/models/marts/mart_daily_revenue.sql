{{ config(materialized='table') }}

SELECT
    oli.order_date,
    u.country,
    COUNT(DISTINCT oli.order_id) AS orders,
    SUM(oli.net_item_revenue_usd) AS net_revenue_usd
FROM {{ ref('order_line_items') }} AS oli
JOIN {{ ref('dim_users') }} AS u
  ON oli.user_id = u.user_id
WHERE oli.is_internal_test = FALSE
  AND oli.order_status = 'completed'
  AND u.is_employee = FALSE
GROUP BY 1, 2
