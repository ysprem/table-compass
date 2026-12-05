"""Read-only PostgreSQL adapter for TableCompass (uses pg_catalog & zero-scan pg_stats)."""

from __future__ import annotations

import os
from typing import Any

from table_compass.adapters.base import WarehouseAdapter, validate_identifier_parts
from table_compass.models import ColumnInfo, StorageMetadata


class PostgresAdapter(WarehouseAdapter):
    """Read-only Postgres adapter reusing DATABASE_URL or standard PG* env vars."""

    dialect = "postgres"

    def _connect(self) -> Any:
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError(
                "PostgreSQL support requires optional dependency 'psycopg'. "
                "Install with: pip install 'table-compass[postgres]'"
            ) from exc

        dsn = self.connection or os.environ.get("DATABASE_URL") or ""
        conn = psycopg.connect(dsn)
        conn.read_only = True
        conn.autocommit = True
        return conn

    def _split_schema_table(self, table_fqn: str) -> tuple[str, str]:
        parts = validate_identifier_parts(table_fqn)
        if len(parts) == 1:
            return "public", parts[0]
        return parts[-2], parts[-1]

    def get_schema(self, table_fqn: str) -> list[ColumnInfo]:
        schema, table = self._split_schema_table(table_fqn)
        sql = """
            SELECT
                a.attname AS column_name,
                pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                NOT a.attnotnull AS is_nullable,
                pg_catalog.col_description(c.oid, a.attnum) AS description
            FROM pg_catalog.pg_attribute a
            JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s
              AND c.relname = %s
              AND a.attnum > 0
              AND NOT a.attisdropped
            ORDER BY a.attnum
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (schema, table))
            rows = cur.fetchall()
        return [
            ColumnInfo(
                name=str(r[0]),
                data_type=str(r[1]),
                nullable=bool(r[2]),
                description=str(r[3]) if r[3] else None,
            )
            for r in rows
        ]

    def get_storage_meta(self, table_fqn: str) -> StorageMetadata:
        schema, table = self._split_schema_table(table_fqn)
        sql = """
            SELECT
                c.reltuples::BIGINT AS approx_rows,
                pg_catalog.pg_total_relation_size(c.oid) AS total_bytes,
                c.relkind,
                pg_catalog.obj_description(c.oid, 'pg_class') AS description
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
            LIMIT 1
        """
        kind_map = {"r": "TABLE", "p": "PARTITIONED_TABLE", "v": "VIEW", "m": "MATERIALIZED_VIEW"}
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (schema, table))
            row = cur.fetchone()
        if not row:
            return StorageMetadata()
        return StorageMetadata(
            row_count=max(0, int(row[0])) if row[0] is not None else None,
            size_bytes=int(row[1]) if row[1] is not None else None,
            table_type=kind_map.get(str(row[2]), str(row[2])),
            description=str(row[3]) if row[3] else None,
        )

    def safe_sample(self, table_fqn: str, limit: int = 5) -> list[dict[str, Any]]:
        schema, table = self._split_schema_table(table_fqn)
        safe_limit = max(1, min(int(limit), 20))
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(f'SELECT * FROM "{schema}"."{table}" LIMIT {safe_limit}')
            col_names = [d.name for d in cur.description]
            rows = cur.fetchall()
        return [{col: str(val) if val is not None else None for col, val in zip(col_names, r)} for r in rows]

    def profile_columns(self, table_fqn: str, columns: list[ColumnInfo]) -> list[ColumnInfo]:
        """Use zero-scan pg_stats catalog view so profiling never scans large tables."""
        schema, table = self._split_schema_table(table_fqn)
        sql = """
            SELECT attname, null_frac, n_distinct
            FROM pg_catalog.pg_stats
            WHERE schemaname = %s AND tablename = %s
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (schema, table))
            rows = cur.fetchall()
        stats_by_col = {str(r[0]).lower(): (r[1], r[2]) for r in rows}
        for col in columns:
            if col.name.lower() in stats_by_col:
                null_frac, n_distinct = stats_by_col[col.name.lower()]
                if null_frac is not None:
                    col.null_pct = round(float(null_frac) * 100.0, 2)
                if n_distinct is not None and float(n_distinct) > 0:
                    col.approx_unique = int(float(n_distinct))
        return columns

    def fetch_query_history(
        self,
        table_fqn: str,
        days: int = 30,
        limit: int = 500,
    ) -> tuple[list[str], str | None]:
        _, table = self._split_schema_table(table_fqn)
        safe_limit = max(1, min(int(limit), 1000))
        sql = """
            SELECT query
            FROM pg_stat_statements
            WHERE lower(query) LIKE %s
            ORDER BY calls DESC
            LIMIT %s
        """
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(sql, (f"%{table.lower()}%", safe_limit))
                queries = [str(r[0]) for r in cur.fetchall() if r[0]]
            return queries, None
        except Exception as exc:
            return [], f"pg_stat_statements unavailable or permission denied: {exc}"

    def dry_run(self, sql: str) -> dict[str, Any]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(f"EXPLAIN (FORMAT JSON) {sql}")
            plan = cur.fetchone()
        return {"supported": True, "dialect": self.dialect, "valid": True, "plan": plan[0] if plan else None}
