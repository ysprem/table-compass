"""Command-line interface for TableCompass (CLI + MCP server launcher)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from table_compass import __version__
from table_compass.adapters.base import get_adapter
from table_compass.dossier import check_dossier, render_dossier, save_dossier
from table_compass.history_miner import mine_query_history
from table_compass.repo_miner import mine_repo_usage
from table_compass.server import run_server
from table_compass.sql_linter import format_lint_report, lint_sql


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="table-compass",
        description="Zero-infrastructure pre-SQL table research plugin & MCP server.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # mcp
    sub.add_parser("mcp", help="Run the TableCompass MCP server over stdio.")

    # mine
    p_mine = sub.add_parser("mine", help="Mine local SQL/dbt/Python/notebook usage for a table.")
    p_mine.add_argument("table", help="Table name or FQN (e.g. prod.analytics.orders).")
    p_mine.add_argument("--repo", default=".", help="Path to local repository (default: .).")

    # inspect
    p_insp = sub.add_parser("inspect", help="Inspect read-only warehouse metadata & safe sample.")
    p_insp.add_argument("table", help="Table name, FQN, or path to a .parquet/.csv file.")
    p_insp.add_argument(
        "--dialect",
        default="duckdb",
        choices=["duckdb", "postgres", "bigquery", "snowflake"],
        help="Warehouse dialect (default: duckdb).",
    )
    p_insp.add_argument("--connection", default=None, help="Database path, DSN, project, or connection name.")
    p_insp.add_argument("--sample", type=int, default=5, help="Sample row count (default: 5).")
    p_insp.add_argument("--no-profile", action="store_true", help="Skip column profiling.")

    # check
    p_chk = sub.add_parser("check", help="Check cached Table Dossier status (fresh/stale/missing).")
    p_chk.add_argument("table", help="Table name or FQN.")
    p_chk.add_argument("--repo", default=".", help="Path to local repository (default: .).")
    p_chk.add_argument("--dialect", default=None, help="Optional dialect to verify live schema hash.")
    p_chk.add_argument("--connection", default=None, help="Optional connection string/path.")

    # research (end-to-end)
    p_res = sub.add_parser(
        "research",
        help="Run full research pass (repo + optional warehouse/history) and write a Table Dossier.",
    )
    p_res.add_argument("table", help="Table name, FQN, or path to a .parquet/.csv file.")
    p_res.add_argument("--repo", default=".", help="Path to local repository (default: .).")
    p_res.add_argument(
        "--dialect",
        default=None,
        choices=["duckdb", "postgres", "bigquery", "snowflake"],
        help="Optional warehouse dialect for live metadata inspection.",
    )
    p_res.add_argument("--connection", default=None, help="Database path, DSN, project, or connection name.")
    p_res.add_argument("--history", action="store_true", help="Also mine optional warehouse query history.")
    p_res.add_argument("--no-save", action="store_true", help="Print dossier without saving to .table-compass/.")

    # lint
    p_lint = sub.add_parser(
        "lint",
        help="Statically lint SQL against cached Table Dossiers, repo usage, and AST guardrails.",
    )
    p_lint.add_argument("sql", nargs="?", default=None, help="Inline SQL string to lint (omit when using --file).")
    p_lint.add_argument(
        "--file",
        "-f",
        dest="sql_file",
        default=None,
        help="Path to a .sql file to lint, or '-' to read from stdin.",
    )
    p_lint.add_argument("--repo", default=".", help="Path to local repository (default: .).")
    p_lint.add_argument(
        "--dialect",
        default=None,
        choices=["duckdb", "postgres", "bigquery", "snowflake"],
        help="Optional warehouse dialect for parsing and metadata fallback.",
    )
    p_lint.add_argument("--connection", default=None, help="Optional database path, DSN, project, or connection name.")
    p_lint.add_argument("--allow-writes", action="store_true", help="Allow INSERT/UPDATE/DELETE/DDL statements.")
    p_lint.add_argument("--strict", action="store_true", help="Exit non-zero on warnings as well as errors.")
    p_lint.add_argument(
        "--no-repo-fallback",
        action="store_true",
        help="Only check cached dossiers (skip live local repo mining fallback).",
    )
    p_lint.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text).",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "mcp":
        run_server()
        return 0

    if args.command == "mine":
        digest = mine_repo_usage(table_name=args.table, repo_path=args.repo)
        print(json.dumps(digest.to_dict(), indent=2))
        return 0

    if args.command == "inspect":
        adapter = get_adapter(dialect=args.dialect, connection=args.connection)
        meta = adapter.inspect_table(
            table_fqn=args.table,
            sample_limit=args.sample,
            include_profile=not args.no_profile,
        )
        print(json.dumps(meta.to_dict(), indent=2))
        return 0

    if args.command == "check":
        live_hash = None
        if args.dialect:
            adapter = get_adapter(dialect=args.dialect, connection=args.connection)
            live_hash = adapter.inspect_table(
                table_fqn=args.table, sample_limit=0, include_profile=False
            ).schema_hash
        status = check_dossier(table_fqn=args.table, repo_path=args.repo, live_schema_hash=live_hash)
        print(json.dumps(status.to_dict(), indent=2))
        return 0

    if args.command == "research":
        sources_used = ["repo_miner"]
        repo_digest = mine_repo_usage(table_name=args.table, repo_path=args.repo)

        table_meta = None
        history_digest = None
        if args.dialect:
            adapter = get_adapter(dialect=args.dialect, connection=args.connection)
            table_meta = adapter.inspect_table(table_fqn=args.table)
            sources_used.append("warehouse_metadata")
            if args.history:
                history_digest = mine_query_history(
                    table_fqn=args.table,
                    dialect=args.dialect,
                    connection=args.connection,
                )
                if history_digest.status == "ok":
                    sources_used.append("query_history")

        markdown = render_dossier(
            table_fqn=args.table,
            repo_digest=repo_digest,
            table_meta=table_meta,
            history_digest=history_digest,
        )

        if not args.no_save:
            saved = save_dossier(
                table_fqn=args.table,
                markdown_body=markdown,
                repo_path=Path(args.repo),
                dialect=args.dialect or "repo-only",
                schema_hash=table_meta.schema_hash if table_meta else None,
                sources_used=sources_used,
            )
            print(f"Saved dossier to {saved}\n", file=sys.stderr)

        print(markdown)
        return 0

    if args.command == "lint":
        if args.sql_file == "-":
            sql_text = sys.stdin.read()
        elif args.sql_file:
            sql_text = Path(args.sql_file).read_text(encoding="utf-8")
        elif args.sql:
            sql_text = args.sql
        else:
            parser.error("Provide an inline SQL query or --file <path> (or --file - for stdin).")

        report = lint_sql(
            sql=sql_text,
            repo_path=args.repo,
            dialect=args.dialect,
            connection=args.connection,
            allow_writes=args.allow_writes,
            strict=args.strict,
            fallback_to_repo=not args.no_repo_fallback,
        )
        if args.format == "json":
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(format_lint_report(report))
        return 0 if report.passed else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
