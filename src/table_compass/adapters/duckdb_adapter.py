"""Read-only DuckDB & local Parquet/CSV adapter for TableCompass."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import duckdb

from table_compass.adapters.base import WarehouseAdapter, validate_identifier_parts
from table_compass.models import ColumnInfo, StorageMetadata


class DuckDBAdapter(WarehouseAdapter):
    """Inspect local DuckDB databases, Parquet files, or CSV files with zero setup."""

    dialect = "duckdb"

    def _is_file_target(self, table_fqn: str) -> bool:
        lower = table_fqn.lower().strip()
        return lower.endswith((".parquet", ".pq", ".csv", ".tsv", ".json", ".ndjson"))

    def _connect(self) -> duckdb.DuckDBPyConnection:
        if self.connection and self.connection != ":memory:":
            return duckdb.connect(self.connection, read_only=True)
        return duckdb.connect(":memory:")

    def _table_ref_sql(self, table_fqn: str) -> str:
        if self._is_file_target(table_fqn):
            path = Path(table_fqn).expanduser().resolve()
            if not path.exists():
                raise FileNotFoundError(f"Data file not found: {path}")
            escaped = str(path).replace("'", "''")
            return f"'{escaped}'"
        parts = validate_identifier_parts(table_fqn)
        return ".".join(f'"{p}"' for p in parts)

    def get_schema(self, table_fqn: str) -> list[ColumnInfo]:
        ref = self._table_ref_sql(table_fqn)
        with self._connect() as conn:
            rows = conn.execute(f"DESCRIBE SELECT * FROM {ref}").fetchall()
        columns: list[ColumnInfo] = []
        for row in rows:
            # DuckDB DESCRIBE columns: column_name, column_type, null, key, default, extra
            col_name = str(row[0])
            col_type = str(row[1])
            nullable = str(row[2]).upper() == "YES" if row[2] is not None else None
            columns.append(ColumnInfo(name=col_name, data_type=col_type, nullable=nullable))
        return columns

    def get_storage_meta(self, table_fqn: str) -> StorageMetadata:
        ref = self._table_ref_sql(table_fqn)
        size_bytes: int | None = None
        table_type = "TABLE"

        if self._is_file_target(table_fqn):
            p = Path(table_fqn).expanduser().resolve()
            size_bytes = p.stat().st_size if p.exists() else None
            table_type = p.suffix.lstrip(".").upper() + "_FILE"
        elif self.connection and os.path.isfile(self.connection):
            size_bytes = os.path.getsize(self.connection)

        with self._connect() as conn:
            row_count = conn.execute(f"SELECT COUNT(*) FROM {ref}").fetchone()[0]
            if not self._is_file_target(table_fqn):
                parts = validate_identifier_parts(table_fqn)
                tname = parts[-1]
                meta_row = conn.execute(
                    "SELECT table_type FROM information_schema.tables WHERE lower(table_name) = lower(?) LIMIT 1",
                    [tname],
                ).fetchone()
                if meta_row and meta_row[0]:
                    table_type = str(meta_row[0])

        return StorageMetadata(
            row_count=int(row_count) if row_count is not None else None,
            size_bytes=size_bytes,
            table_type=table_type,
        )

    def safe_sample(self, table_fqn: str, limit: int = 5) -> list[dict[str, Any]]:
        ref = self._table_ref_sql(table_fqn)
        safe_limit = max(1, min(int(limit), 20))
        with self._connect() as conn:
            rel = conn.execute(f"SELECT * FROM {ref} LIMIT {safe_limit}")
            col_names = [desc[0] for desc in rel.description]
            rows = rel.fetchall()
        return [
            {col: _stringify_value(val) for col, val in zip(col_names, row)}
            for row in rows
        ]

    def profile_columns(self, table_fqn: str, columns: list[ColumnInfo]) -> list[ColumnInfo]:
        ref = self._table_ref_sql(table_fqn)
        with self._connect() as conn:
            rel = conn.execute(f"SUMMARIZE SELECT * FROM {ref}")
            headers = [d[0] for d in rel.description]
            summary_rows = [dict(zip(headers, r)) for r in rel.fetchall()]

        by_name = {str(r.get("column_name", "")).lower(): r for r in summary_rows}
        for col in columns:
            stats = by_name.get(col.name.lower())
            if not stats:
                continue
            null_pct = stats.get("null_percentage")
            if null_pct is not None:
                try:
                    col.null_pct = round(float(str(null_pct).rstrip("%")), 2)
                except ValueError:
                    pass
            approx_u = stats.get("approx_unique")
            if approx_u is not None:
                try:
                    col.approx_unique = int(approx_u)
                except (ValueError, TypeError):
                    pass
            if stats.get("min") is not None:
                col.min_value = _truncate(str(stats["min"]))
            if stats.get("max") is not None:
                col.max_value = _truncate(str(stats["max"]))
        return columns

    def dry_run(self, sql: str) -> dict[str, Any]:
        with self._connect() as conn:
            plan = conn.execute(f"EXPLAIN {sql}").fetchall()
        return {
            "supported": True,
            "dialect": self.dialect,
            "valid": True,
            "plan_lines": len(plan),
        }


def _stringify_value(val: Any) -> Any:
    if val is None or isinstance(val, (int, float, bool)):
        return val
    return _truncate(str(val), max_len=120)


def _truncate(text: str, max_len: int = 80) -> str:
    return text if len(text) <= max_len else text[: max_len - 3] + "..."
