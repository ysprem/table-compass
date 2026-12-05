{{ config(materialized='table') }}

SELECT
    o.order_id,
    li.line_item_id,
    o.user_id,
    o.order_date,
    o.order_status,
    o.is_internal_test,
    li.sku,
    li.net_item_revenue_usd,
    o.order_total_usd,
    o.legacy_gross_revenue
FROM {{ source('raw', 'shopify_orders') }} AS o
JOIN {{ source('raw', 'shopify_line_items') }} AS li
  ON o.order_id = li.order_id
