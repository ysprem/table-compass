"""Example analyst Python script containing embedded warehouse SQL."""

COHORT_REVENUE_SQL = """
SELECT
    u.signup_date,
    SUM(o.net_item_revenue_usd) AS cohort_net_revenue
FROM order_line_items AS o
JOIN dim_users AS u
  ON o.user_id = u.user_id
WHERE o.is_internal_test = FALSE
  AND o.order_status = 'completed'
GROUP BY 1
"""
