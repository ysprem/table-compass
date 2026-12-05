"""Tests for dossier caching, drift detection, human-notes preservation, CLI, and MCP tools."""

import json
from pathlib import Path

from examples.demo_ecommerce.build_demo_db import build_demo_db
from table_compass.adapters.duckdb_adapter import DuckDBAdapter
from table_compass.cli import main as cli_main
from table_compass.dossier import (
    HUMAN_NOTES_END,
    HUMAN_NOTES_START,
    check_dossier,
    render_dossier,
    save_dossier,
)
from table_compass.repo_miner import mine_repo_usage
from table_compass.server import check_dossier as mcp_check_dossier
from table_compass.server import mine_repo_usage as mcp_mine_repo_usage
from table_compass.server import research_table as mcp_research_table

DEMO_REPO = Path(__file__).resolve().parent.parent / "examples" / "demo_ecommerce"


def test_dossier_lifecycle_fresh_stale_and_preserves_human_notes(tmp_path: Path) -> None:
    # 1. Missing initially
    st0 = check_dossier("analytics.orders", repo_path=tmp_path)
    assert st0.status == "missing"

    # 2. Save initial dossier
    saved = save_dossier(
        table_fqn="analytics.orders",
        markdown_body="# `analytics.orders`\n\nInitial auto-generated summary.",
        repo_path=tmp_path,
        dialect="duckdb",
        schema_hash="aaaa1111bbbb2222",
        sources_used=["repo_miner"],
    )
    assert saved.is_file()

    # Add custom human note
    text = saved.read_text(encoding="utf-8")
    custom_note = (
        f"{HUMAN_NOTES_START}\n"
        "## Human Notes\n"
        "- Q2 2026 EU backfill duplicated 3 days of rows; filter out batch_id = 99.\n"
        f"{HUMAN_NOTES_END}"
    )
    updated = text.split(HUMAN_NOTES_START)[0] + custom_note + "\n"
    saved.write_text(updated, encoding="utf-8")

    # 3. Fresh when live hash matches
    st1 = check_dossier("analytics.orders", repo_path=tmp_path, live_schema_hash="aaaa1111bbbb2222")
    assert st1.status == "fresh"

    # 4. Stale when live schema hash changes
    st2 = check_dossier("analytics.orders", repo_path=tmp_path, live_schema_hash="ffff9999eeee8888")
    assert st2.status == "stale"

    # 5. Refreshing preserves human notes automatically
    save_dossier(
        table_fqn="analytics.orders",
        markdown_body="# `analytics.orders`\n\nRefreshed summary v2.",
        repo_path=tmp_path,
        dialect="duckdb",
        schema_hash="ffff9999eeee8888",
        sources_used=["repo_miner", "warehouse_metadata"],
    )
    refreshed = saved.read_text(encoding="utf-8")
    assert "Refreshed summary v2." in refreshed
    assert "Q2 2026 EU backfill duplicated 3 days of rows" in refreshed


def test_render_dossier_highlights_traps(tmp_path: Path) -> None:
    db_file = build_demo_db(tmp_path / "warehouse.duckdb")
    repo_digest = mine_repo_usage("order_line_items", repo_path=DEMO_REPO)
    table_meta = DuckDBAdapter(str(db_file)).inspect_table("order_line_items")

    md = render_dossier("order_line_items", repo_digest=repo_digest, table_meta=table_meta)
    assert "is_internal_test" in md
    assert "order_status = 'completed'" in md
    assert "dim_users" in md
    assert "legacy_gross_revenue" in md
    assert "High nulls" in md
    assert "Unused in observed queries" in md


def test_mcp_tools_and_cli_end_to_end(tmp_path: Path, capsys) -> None:
    db_file = build_demo_db(tmp_path / "warehouse.duckdb")

    # MCP mine_repo_usage
    mine_json = json.loads(mcp_mine_repo_usage("order_line_items", repo_path=str(DEMO_REPO)))
    assert mine_json["matching_queries"] == 4

    # MCP research_table (save into tmp_path so we don't dirty demo repo)
    # Copy nothing — save=False verifies full pipeline cleanly
    res_json = json.loads(
        mcp_research_table(
            table_fqn="order_line_items",
            repo_path=str(DEMO_REPO),
            dialect="duckdb",
            connection=str(db_file),
            save=False,
        )
    )
    assert "repo_miner" in res_json["sources_used"]
    assert "warehouse_metadata" in res_json["sources_used"]
    assert "legacy_gross_revenue" in res_json["dossier_markdown"]

    # MCP check_dossier on clean tmp_path
    chk_json = json.loads(mcp_check_dossier("order_line_items", repo_path=str(tmp_path)))
    assert chk_json["status"] == "missing"

    # CLI research --no-save
    rc = cli_main(
        [
            "research",
            "order_line_items",
            "--repo",
            str(DEMO_REPO),
            "--dialect",
            "duckdb",
            "--connection",
            str(db_file),
            "--no-save",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "# `order_line_items`" in captured.out
