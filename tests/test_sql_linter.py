"""Tests for TableCompass pre-SQL AST guardrail & dossier linter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from examples.demo_ecommerce.build_demo_db import build_demo_db
from table_compass.adapters.duckdb_adapter import DuckDBAdapter
from table_compass.cli import main as cli_main
from table_compass.dossier import parse_dossier_guardrails, render_dossier, save_dossier
from table_compass.repo_miner import mine_repo_usage
from table_compass.server import lint_sql as mcp_lint_sql
from table_compass.sql_linter import format_lint_report, lint_sql

DEMO_REPO = Path(__file__).resolve().parent.parent / "examples" / "demo_ecommerce"


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE order_line_items",
        "DELETE FROM order_line_items WHERE order_id = 1",
        "UPDATE order_line_items SET order_status = 'cancelled'",
        "INSERT INTO order_line_items (order_id) VALUES (1)",
        "CREATE TABLE evil AS SELECT 1",
        "ALTER TABLE order_line_items ADD COLUMN x INT",
        "TRUNCATE TABLE order_line_items",
        "WITH d AS (SELECT 1) DELETE FROM order_line_items",
        "SELECT 1; DROP TABLE order_line_items",
        "EXPLAIN DELETE FROM order_line_items",
    ],
)
def test_read_only_firewall_blocks_write_statements(sql: str, tmp_path: Path) -> None:
    report = lint_sql(sql, repo_path=tmp_path, fallback_to_repo=False)
    assert report.passed is False
    codes = {f.code for f in report.findings}
    assert "WRITE_STATEMENT" in codes
    assert report.summary["error"] >= 1


def test_allow_writes_permits_dml_statements(tmp_path: Path) -> None:
    report = lint_sql(
        "DELETE FROM order_line_items WHERE order_id = 1",
        repo_path=tmp_path,
        allow_writes=True,
        fallback_to_repo=False,
    )
    assert report.passed is True
    assert all(f.code != "WRITE_STATEMENT" for f in report.findings)


def test_select_star_unbounded_vs_safe_patterns(tmp_path: Path) -> None:
    # Unbounded SELECT * flagged
    bad = lint_sql("SELECT * FROM order_line_items", repo_path=tmp_path, fallback_to_repo=False)
    assert any(f.code == "SELECT_STAR_UNBOUNDED" for f in bad.findings)

    # Qualified SELECT t.* without LIMIT flagged
    bad_qual = lint_sql(
        "SELECT o.* FROM order_line_items AS o", repo_path=tmp_path, fallback_to_repo=False
    )
    assert any(f.code == "SELECT_STAR_UNBOUNDED" for f in bad_qual.findings)

    # Bounded SELECT * LIMIT 10 is clean
    ok_limit = lint_sql(
        "SELECT * FROM order_line_items LIMIT 10", repo_path=tmp_path, fallback_to_repo=False
    )
    assert all(f.code != "SELECT_STAR_UNBOUNDED" for f in ok_limit.findings)

    # COUNT(*) is clean
    ok_count = lint_sql(
        "SELECT COUNT(*) FROM order_line_items", repo_path=tmp_path, fallback_to_repo=False
    )
    assert all(f.code != "SELECT_STAR_UNBOUNDED" for f in ok_count.findings)

    # EXISTS (SELECT * FROM ...) is clean
    ok_exists = lint_sql(
        "SELECT 1 WHERE EXISTS (SELECT * FROM order_line_items WHERE order_id = 1)",
        repo_path=tmp_path,
        fallback_to_repo=False,
    )
    assert all(f.code != "SELECT_STAR_UNBOUNDED" for f in ok_exists.findings)


def test_lint_against_cached_dossier_catches_all_traps(tmp_path: Path) -> None:
    db_file = build_demo_db(tmp_path / "warehouse.duckdb")
    repo_digest = mine_repo_usage("order_line_items", repo_path=DEMO_REPO)
    table_meta = DuckDBAdapter(str(db_file)).inspect_table("order_line_items")
    table_meta.storage.partition_columns = ["order_date"]

    md = render_dossier("analytics.order_line_items", repo_digest=repo_digest, table_meta=table_meta)
    save_dossier(
        table_fqn="analytics.order_line_items",
        markdown_body=md,
        repo_path=tmp_path,
        dialect="duckdb",
        schema_hash=table_meta.schema_hash,
        sources_used=["repo_miner", "warehouse_metadata"],
    )

    # Verify guardrail parsing directly
    parsed = parse_dossier_guardrails(
        (tmp_path / ".table-compass/tables/analytics.order_line_items.md").read_text(encoding="utf-8"),
        table_fqn="analytics.order_line_items",
    )
    assert "order_date" in parsed.partition_columns
    assert "order_id" in parsed.dedup_partition_keys
    assert "legacy_gross_revenue" in parsed.trap_columns
    assert "order_total_usd" in parsed.non_additive_columns

    # Naive LLM query triggering partition, tribal filters, grain fan-out, deprecated col, and bad join
    naive_sql = """
    SELECT
        SUM(o.order_total_usd) AS bad_revenue,
        SUM(o.legacy_gross_revenue) AS deprecated_rev,
        COUNT(o.order_id) AS bad_order_count
    FROM order_line_items AS o
    JOIN dim_users AS u
      ON o.order_id = u.user_id
    """
    report = lint_sql(naive_sql, repo_path=tmp_path, fallback_to_repo=False)
    codes = {f.code for f in report.findings}

    assert report.passed is False  # MISSING_PARTITION_FILTER is an error
    assert "MISSING_PARTITION_FILTER" in codes
    assert "MISSING_TRIBAL_FILTER" in codes
    assert "DEPRECATED_OR_TRAP_COLUMN" in codes
    assert "GRAIN_FANOUT_RISK" in codes
    assert "UNVERIFIED_JOIN" in codes
    # Matched cached analytics.order_line_items.md even though query used unqualified order_line_items!
    assert report.dossiers_used["order_line_items"].startswith("dossier:")

    # Fixed query passes cleanly even in strict mode!
    fixed_sql = """
    WITH dedup_orders AS (
        SELECT
            o.order_id,
            o.user_id,
            o.order_total_usd
        FROM order_line_items AS o
        WHERE o.order_date >= DATE '2026-01-01'
          AND o.is_internal_test = FALSE
          AND o.order_status = 'completed'
        QUALIFY ROW_NUMBER() OVER (PARTITION BY o.order_id ORDER BY o.line_item_id) = 1
    )
    SELECT
        u.country,
        SUM(d.order_total_usd) AS total_order_value_usd,
        COUNT(DISTINCT d.order_id) AS completed_orders
    FROM dedup_orders AS d
    JOIN dim_users AS u
      ON d.user_id = u.user_id
    GROUP BY 1
    """
    clean_report = lint_sql(fixed_sql, repo_path=tmp_path, strict=True, fallback_to_repo=False)
    assert clean_report.passed is True
    assert clean_report.findings == []


def test_all_demo_canonical_queries_pass_strict_lint() -> None:
    """Zero false positives on the demo repo's canonical SQL queries."""
    for rel_path in (
        "models/marts/mart_daily_revenue.sql",
        "analyses/weekly_exec_kpi.sql",
        "analyses/order_dedup_ltv.sql",
    ):
        sql = (DEMO_REPO / rel_path).read_text(encoding="utf-8")
        report = lint_sql(sql, repo_path=DEMO_REPO, dialect="duckdb", strict=True)
        assert report.passed is True, f"Unexpected lint findings in {rel_path}: {report.findings}"
        assert report.summary["error"] == 0
        assert report.summary["warning"] == 0


def test_repo_fallback_catches_traps_without_cached_dossier(tmp_path: Path) -> None:
    db_file = build_demo_db(tmp_path / "warehouse.duckdb")
    naive_sql = "SELECT SUM(order_total_usd), SUM(legacy_gross_revenue) FROM order_line_items"

    report = lint_sql(
        naive_sql,
        repo_path=DEMO_REPO,
        dialect="duckdb",
        connection=str(db_file),
        strict=True,
    )
    assert report.passed is False
    codes = {f.code for f in report.findings}
    assert "MISSING_TRIBAL_FILTER" in codes
    assert "GRAIN_FANOUT_RISK" in codes
    assert "DEPRECATED_OR_TRAP_COLUMN" in codes
    assert "repo_miner" in report.dossiers_used["order_line_items"]

    text_out = format_lint_report(report)
    assert "TableCompass SQL Lint: FAIL" in text_out
    assert "GRAIN_FANOUT_RISK" in text_out


def test_mcp_lint_sql_and_cli_lint_end_to_end(tmp_path: Path, capsys) -> None:
    bad_sql = "SELECT SUM(order_total_usd) FROM order_line_items"

    # MCP tool
    mcp_res = json.loads(mcp_lint_sql(bad_sql, repo_path=str(DEMO_REPO), strict=True))
    assert mcp_res["passed"] is False
    assert any(f["code"] == "GRAIN_FANOUT_RISK" for f in mcp_res["findings"])

    # CLI inline SQL with --strict -> exit code 1
    rc_fail = cli_main(["lint", bad_sql, "--repo", str(DEMO_REPO), "--strict", "--format", "json"])
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["passed"] is False

    # CLI --file on canonical good query -> exit code 0
    rc_pass = cli_main(
        [
            "lint",
            "--file",
            str(DEMO_REPO / "analyses" / "weekly_exec_kpi.sql"),
            "--repo",
            str(DEMO_REPO),
            "--strict",
        ]
    )
    assert rc_pass == 0
    out_pass = capsys.readouterr().out
    assert "TableCompass SQL Lint: PASS" in out_pass


def test_soft_delete_is_null_filter_column_not_flagged_as_trap(tmp_path: Path) -> None:
    """Columns like `deleted_at` are >90% NULL by design when used in active `IS NULL` filters."""
    # Even a v0.1-formatted dossier that wrote 'High nulls (96%)' should not trigger a false trap
    # when `deleted_at IS NULL` is a recurring Standard Filter.
    legacy_dossier = """---
table: dim_customers
dialect: duckdb
schema_hash: deadbeef12345678
researched_at: 2026-12-23T00:00:00Z
sources_used:
  - repo_miner
  - warehouse_metadata
---

# `dim_customers`

## Standard Filters (Tribal Rules)
- `dim_customers.is_employee = FALSE` _(seen in 7/7 queries)_
- `dim_customers.deleted_at IS NULL` _(seen in 7/7 queries)_

## Columns & Potential Traps
| Column | Type | Null % | Unique | Query Refs | Notes |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `customer_id` | `VARCHAR` | 0.0% | 200 | 7 | — |
| `is_employee` | `BOOLEAN` | 0.0% | 2 | 7 | — |
| `deleted_at` | `TIMESTAMP` | 96.0% | 1 | 7 | High nulls (96%) |
| `legacy_crm_id` | `VARCHAR` | 94.0% | 3 | 0 | Unused in observed queries — verify before using; High nulls (94%) |
"""
    save_dossier(
        table_fqn="dim_customers",
        markdown_body=legacy_dossier,
        repo_path=tmp_path,
        dialect="duckdb",
        schema_hash="deadbeef12345678",
        sources_used=["repo_miner", "warehouse_metadata"],
    )

    guardrails = parse_dossier_guardrails(legacy_dossier, table_fqn="dim_customers")
    assert "deleted_at" not in guardrails.trap_columns
    assert "legacy_crm_id" in guardrails.trap_columns

    good_sql = """
    SELECT COUNT(*)
    FROM dim_customers
    WHERE is_employee = FALSE
      AND deleted_at IS NULL
    """
    ok_report = lint_sql(good_sql, repo_path=tmp_path, strict=True, fallback_to_repo=False)
    assert ok_report.passed is True
    assert ok_report.findings == []

    bad_sql = """
    SELECT legacy_crm_id
    FROM dim_customers
    WHERE is_employee = FALSE
      AND deleted_at IS NULL
    """
    bad_report = lint_sql(bad_sql, repo_path=tmp_path, strict=True, fallback_to_repo=False)
    assert bad_report.passed is False
    assert [f.code for f in bad_report.findings] == ["DEPRECATED_OR_TRAP_COLUMN"]


def test_reproducible_ab_benchmark_and_strict_lint_precision(tmp_path: Path) -> None:
    """Verify the 6-table A/B benchmark reproduces cleanly and lint_sql has 0 false positives."""
    from examples.benchmark.run_ab_benchmark import run_benchmark

    res = run_benchmark(work_dir=tmp_path)
    assert res["control"]["correct"] == 2
    assert res["control"]["total"] == 8
    assert res["control"]["lint_strict_passed"] == 2

    assert res["treatment"]["correct"] == 7
    assert res["treatment"]["total"] == 8
    assert res["treatment"]["lint_strict_passed"] == 8


