"""Integration tests for local repo mining and the DuckDB / Parquet adapter."""

from pathlib import Path

import duckdb

from examples.demo_ecommerce.build_demo_db import build_demo_db
from table_compass.adapters.duckdb_adapter import DuckDBAdapter
from table_compass.repo_miner import mine_repo_usage

DEMO_REPO = Path(__file__).resolve().parent.parent / "examples" / "demo_ecommerce"


def test_mine_demo_ecommerce_repo() -> None:
    digest = mine_repo_usage("order_line_items", repo_path=DEMO_REPO)

    assert digest.matching_queries == 4
    assert "models/marts/order_line_items.sql" in digest.definition_files
    assert "raw.shopify_orders" in digest.upstream_tables
    assert "raw.shopify_line_items" in digest.upstream_tables

    assert digest.dbt_description is not None
    assert "Line-item grain" in digest.dbt_description
    assert "legacy_gross_revenue" in digest.dbt_column_descriptions

    # Canonical join to dim_users detected across SQL, dbt, and Python script
    assert any(j.target_table == "dim_users" and j.count >= 2 for j in digest.joins)

    # Tribal filters detected across all 4 queries
    assert any("is_internal_test" in f.predicate and f.count == 4 for f in digest.filters)
    assert any("order_status = 'completed'" in f.predicate and f.count == 4 for f in digest.filters)

    # Deduplication QUALIFY idiom detected
    assert any("ROW_NUMBER" in d.pattern for d in digest.dedup_patterns)

    # Active column used frequently, deprecated column never used
    assert digest.column_usage.get("net_item_revenue_usd", 0) >= 3
    assert digest.column_usage.get("legacy_gross_revenue", 0) == 0


def test_duckdb_adapter_inspects_demo_warehouse(tmp_path: Path) -> None:
    db_file = build_demo_db(tmp_path / "warehouse.duckdb")
    adapter = DuckDBAdapter(connection=str(db_file))

    meta = adapter.inspect_table("order_line_items", sample_limit=3, include_profile=True)

    assert meta.dialect == "duckdb"
    assert meta.storage.row_count == 8
    assert len(meta.sample_rows) == 3
    assert len(meta.schema_hash) == 16

    cols = {c.name: c for c in meta.columns}
    assert "net_item_revenue_usd" in cols
    assert cols["legacy_gross_revenue"].null_pct is not None
    assert cols["legacy_gross_revenue"].null_pct > 80.0

    dry = adapter.dry_run("SELECT COUNT(*) FROM order_line_items")
    assert dry["valid"] is True


def test_duckdb_adapter_inspects_direct_parquet_file(tmp_path: Path) -> None:
    pq_path = tmp_path / "events.parquet"
    with duckdb.connect(":memory:") as conn:
        conn.execute(
            f"""
            COPY (
                SELECT 1 AS event_id, 'click' AS event_type, NULL::VARCHAR AS legacy_col
                UNION ALL
                SELECT 2 AS event_id, 'view' AS event_type, NULL::VARCHAR AS legacy_col
            ) TO '{pq_path}' (FORMAT PARQUET)
            """
        )

    adapter = DuckDBAdapter()
    meta = adapter.inspect_table(str(pq_path), sample_limit=2, include_profile=True)
    assert meta.storage.row_count == 2
    assert meta.storage.table_type == "PARQUET_FILE"
    assert len(meta.columns) == 3
    assert len(meta.sample_rows) == 2
