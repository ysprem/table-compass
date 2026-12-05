"""FastMCP stdio server exposing TableCompass tools to Antigravity, Claude Code, and Codex."""

from __future__ import annotations

import json
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - MCP SDK v1 compatibility
    from mcp.server.fastmcp import FastMCP as _MCPServer

from table_compass.adapters.base import get_adapter
from table_compass.dossier import check_dossier as _check_dossier
from table_compass.dossier import render_dossier
from table_compass.dossier import save_dossier as _save_dossier
from table_compass.history_miner import mine_query_history as _mine_query_history
from table_compass.repo_miner import mine_repo_usage as _mine_repo_usage
from table_compass.sql_linter import lint_sql as _lint_sql

mcp = _MCPServer(
    "table-compass",
    instructions=(
        "Zero-infrastructure pre-SQL table research server. Use these tools to research an "
        "unfamiliar table (cached dossiers, local repo SQL/dbt mining, read-only warehouse "
        "metadata, and optional query-history digests) before writing analytical SQL."
    ),
)


@mcp.tool()
def check_dossier(
    table_fqn: str,
    repo_path: str = ".",
    live_schema_hash: str | None = None,
) -> str:
    """Check if a cached Table Dossier exists in .table-compass/tables/ and whether it is fresh."""
    status = _check_dossier(
        table_fqn=table_fqn,
        repo_path=repo_path,
        live_schema_hash=live_schema_hash,
    )
    return json.dumps(status.to_dict(), indent=2)


@mcp.tool()
def mine_repo_usage(table_name: str, repo_path: str = ".") -> str:
    """Mine local .sql, dbt, .py, .ipynb, and .lkml files with sqlglot (zero DB credentials needed).

    Returns upstream lineage, canonical JOIN predicates, recurring WHERE filters, deduplication
    idioms, column usage counts, and file citations.
    """
    digest = _mine_repo_usage(table_name=table_name, repo_path=repo_path)
    return json.dumps(digest.to_dict(), indent=2)


@mcp.tool()
def inspect_table(
    table_fqn: str,
    dialect: str = "duckdb",
    connection: str | None = None,
    sample_limit: int = 5,
    include_profile: bool = True,
) -> str:
    """Inspect read-only schema, storage/partition metadata, column profile, and safe sample rows.

    Supported dialects: duckdb (including direct .parquet/.csv paths), postgres, bigquery, snowflake.
    """
    adapter = get_adapter(dialect=dialect, connection=connection)
    meta = adapter.inspect_table(
        table_fqn=table_fqn,
        sample_limit=sample_limit,
        include_profile=include_profile,
    )
    return json.dumps(meta.to_dict(), indent=2)


@mcp.tool()
def mine_query_history(
    table_fqn: str,
    dialect: str,
    connection: str | None = None,
    days: int = 30,
    limit: int = 500,
) -> str:
    """Mine bounded warehouse query history locally via sqlglot and return a compact statistical digest.

    Never returns raw SQL or sensitive literals. Gracefully reports unavailable if permission denied.
    """
    digest = _mine_query_history(
        table_fqn=table_fqn,
        dialect=dialect,
        connection=connection,
        days=days,
        limit=limit,
    )
    return json.dumps(digest.to_dict(), indent=2)


@mcp.tool()
def save_dossier(
    table_fqn: str,
    markdown_body: str,
    repo_path: str = ".",
    dialect: str = "unknown",
    schema_hash: str | None = None,
    sources_used: list[str] | None = None,
) -> str:
    """Save or refresh a Table Dossier in .table-compass/tables/, preserving any existing Human Notes."""
    saved_path = _save_dossier(
        table_fqn=table_fqn,
        markdown_body=markdown_body,
        repo_path=repo_path,
        dialect=dialect,
        schema_hash=schema_hash,
        sources_used=sources_used,
    )
    return json.dumps({"saved_path": str(saved_path), "table_fqn": table_fqn}, indent=2)


@mcp.tool()
def dry_run_sql(
    sql: str,
    dialect: str = "duckdb",
    connection: str | None = None,
) -> str:
    """Validate SQL syntax and estimate scan cost / query plan without executing the query."""
    adapter = get_adapter(dialect=dialect, connection=connection)
    result: dict[str, Any] = adapter.dry_run(sql)
    return json.dumps(result, indent=2)


@mcp.tool()
def research_table(
    table_fqn: str,
    repo_path: str = ".",
    dialect: str | None = None,
    connection: str | None = None,
    include_history: bool = False,
    save: bool = True,
) -> str:
    """All-in-one research pass: mines repo, optionally inspects warehouse & history, and renders/saves a dossier."""
    sources_used: list[str] = ["repo_miner"]
    repo_digest = _mine_repo_usage(table_name=table_fqn, repo_path=repo_path)

    table_meta = None
    history_digest = None
    if dialect:
        adapter = get_adapter(dialect=dialect, connection=connection)
        table_meta = adapter.inspect_table(table_fqn=table_fqn)
        sources_used.append("warehouse_metadata")
        if include_history:
            history_digest = _mine_query_history(
                table_fqn=table_fqn, dialect=dialect, connection=connection
            )
            if history_digest.status == "ok":
                sources_used.append("query_history")

    markdown = render_dossier(
        table_fqn=table_fqn,
        repo_digest=repo_digest,
        table_meta=table_meta,
        history_digest=history_digest,
    )
    saved_path = None
    if save:
        saved_path = str(
            _save_dossier(
                table_fqn=table_fqn,
                markdown_body=markdown,
                repo_path=repo_path,
                dialect=dialect or "repo-only",
                schema_hash=table_meta.schema_hash if table_meta else None,
                sources_used=sources_used,
            )
        )

    return json.dumps(
        {
            "table_fqn": table_fqn,
            "saved_path": saved_path,
            "sources_used": sources_used,
            "dossier_markdown": markdown,
        },
        indent=2,
    )


@mcp.tool()
def lint_sql(
    sql: str,
    repo_path: str = ".",
    dialect: str | None = None,
    connection: str | None = None,
    allow_writes: bool = False,
    strict: bool = False,
    fallback_to_repo: bool = True,
) -> str:
    """Statically lint candidate SQL against cached Table Dossiers, repo usage, and AST guardrails.

    Catches non-read-only DDL/DML writes, unbounded SELECT *, missing partition filters,
    missing tribal WHERE filters, deprecated/high-null trap columns, grain fan-out aggregations,
    and non-canonical join keys before execution.
    """
    report = _lint_sql(
        sql=sql,
        repo_path=repo_path,
        dialect=dialect,
        connection=connection,
        allow_writes=allow_writes,
        strict=strict,
        fallback_to_repo=fallback_to_repo,
    )
    return json.dumps(report.to_dict(), indent=2)


def run_server() -> None:
    """Start the TableCompass MCP server over stdio."""
    mcp.run(transport="stdio")
