"""Unit tests for the sqlglot-powered SQL AST analyzer."""

from table_compass.sql_analyzer import (
    SqlSnippet,
    analyze_sql_corpus,
    preprocess_dbt_sql,
    tables_match,
)


def test_tables_match_across_qualification_levels() -> None:
    assert tables_match("prod.analytics.orders", "orders")
    assert tables_match("analytics.orders", "prod.analytics.orders")
    assert tables_match("`prod`.`analytics`.`ORDERS`", "orders")
    assert not tables_match("order_items", "orders")


def test_preprocess_dbt_sql_extracts_refs_and_sources() -> None:
    dbt_sql = """
    {{ config(materialized='table') }}
    SELECT * FROM {{ ref('stg_orders') }} o
    JOIN {{ source('raw', 'customers') }} c ON o.customer_id = c.id
    """
    cleaned, refs = preprocess_dbt_sql(dbt_sql)
    assert "stg_orders" in cleaned
    assert "raw.customers" in cleaned
    assert refs == ["stg_orders", "raw.customers"]


def test_analyze_sql_corpus_normalizes_aliases_joins_filters_and_dedup() -> None:
    snippets = [
        SqlSnippet(
            sql="""
            SELECT oli.order_id, SUM(oli.net_item_revenue_usd)
            FROM analytics.order_line_items oli
            JOIN analytics.dim_users u ON oli.user_id = u.user_id
            WHERE oli.is_internal_test = FALSE AND oli.order_status = 'completed'
            GROUP BY 1
            """,
            source="q1.sql",
        ),
        SqlSnippet(
            sql="""
            SELECT o.order_id, o.net_item_revenue_usd
            FROM prod.analytics.order_line_items o
            JOIN dim_users du ON o.user_id = du.user_id
            WHERE o.is_internal_test = FALSE AND o.order_status = 'completed'
            QUALIFY ROW_NUMBER() OVER (PARTITION BY o.order_id ORDER BY o.line_item_id) = 1
            """,
            source="q2.sql",
        ),
    ]

    result = analyze_sql_corpus(snippets, target_table="order_line_items")

    assert result.matching_queries == 2
    assert len(result.joins) == 1
    assert result.joins[0].target_table == "dim_users"
    assert result.joins[0].count == 2
    assert "order_line_items.user_id = dim_users.user_id" in result.joins[0].condition

    predicates = {f.predicate: f.count for f in result.filters}
    assert any("is_internal_test" in p and cnt == 2 for p, cnt in predicates.items())
    assert any("order_status = 'completed'" in p and cnt == 2 for p, cnt in predicates.items())

    assert len(result.dedup_patterns) >= 1
    assert result.column_usage["net_item_revenue_usd"] == 2
    assert "legacy_gross_revenue" not in result.column_usage


def test_sensitive_literal_redaction_in_history_mode() -> None:
    snippets = [
        SqlSnippet(
            sql="SELECT * FROM users WHERE email = 'alice.smith@example.com' AND status = 'active'",
            source="history#1",
        )
    ]
    result = analyze_sql_corpus(snippets, target_table="users", redact_sensitive=True)
    preds = [f.predicate for f in result.filters]
    assert any("<REDACTED>" in p for p in preds)
    assert not any("alice.smith@example.com" in p for p in preds)
    assert any("'active'" in p for p in preds)
