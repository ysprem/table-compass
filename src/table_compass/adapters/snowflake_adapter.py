"""Read-only Snowflake adapter for TableCompass (TABLESAMPLE + time-bounded QUERY_HISTORY)."""

from __future__ import annotations

import os
from typing import Any

from table_compass.adapters.base import WarehouseAdapter, validate_identifier_parts
from table_compass.models import ColumnInfo, StorageMetadata


class SnowflakeAdapter(WarehouseAdapter):
    """Read-only Snowflake adapter using ambient SNOWFLAKE_* env vars or named connection."""

    dialect = "snowflake"

    def _connect(self) -> Any:
        try:
            import snowflake.connector
        except ImportError as exc:
            raise RuntimeError(
                "Snowflake support requires optional dependency 'snowflake-connector-python'. "
                "Install with: pip install 'table-compass[snowflake]'"
            ) from exc

        if self.connection:
            return snowflake.connector.connect(connection_name=self.connection)

        return snowflake.connector.connect(
            account=os.environ.get("SNOWFLAKE_ACCOUNT"),
            user=os.environ.get("SNOWFLAKE_USER"),
            password=os.environ.get("SNOWFLAKE_PASSWORD"),
            authenticator=os.environ.get("SNOWFLAKE_AUTHENTICATOR"),
            warehouse=os.environ.get("SNOWFLAKE_WAREHOUSE"),
            database=os.environ.get("SNOWFLAKE_DATABASE"),
            schema=os.environ.get("SNOWFLAKE_SCHEMA"),
            role=os.environ.get("SNOWFLAKE_ROLE"),
        )

    def _split_parts(self, table_fqn: str) -> tuple[str | None, str | None, str]:
        parts = validate_identifier_parts(table_fqn)
        if len(parts) >= 3:
            return parts[-3].upper(), parts[-2].upper(), parts[-1].upper()
        if len(parts) == 2:
            return None, parts[0].upper(), parts[1].upper()
        return None, None, parts[0].upper()

    def get_schema(self, table_fqn: str) -> list[ColumnInfo]:
        db, schema, table = self._split_parts(table_fqn)
        prefix = f'"{db}".' if db else ""
        sql = f"""
            SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COMMENT
            FROM {prefix}INFORMATION_SCHEMA.COLUMNS
            WHERE UPPER(TABLE_NAME) = %s
              AND (%s IS NULL OR UPPER(TABLE_SCHEMA) = %s)
            ORDER BY ORDINAL_POSITION
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (table, schema, schema))
            rows = cur.fetchall()
        return [
            ColumnInfo(
                name=str(r[0]),
                data_type=str(r[1]),
                nullable=str(r[2]).upper() == "YES",
                description=str(r[3]) if r[3] else None,
            )
            for r in rows
        ]

    def get_storage_meta(self, table_fqn: str) -> StorageMetadata:
        db, schema, table = self._split_parts(table_fqn)
        prefix = f'"{db}".' if db else ""
        sql = f"""
            SELECT ROW_COUNT, BYTES, CLUSTERING_KEY, LAST_ALTERED, TABLE_TYPE, COMMENT
            FROM {prefix}INFORMATION_SCHEMA.TABLES
            WHERE UPPER(TABLE_NAME) = %s
              AND (%s IS NULL OR UPPER(TABLE_SCHEMA) = %s)
            LIMIT 1
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (table, schema, schema))
            row = cur.fetchone()
        if not row:
            return StorageMetadata()
        clusters = [c.strip() for c in str(row[2]).split(",")] if row[2] else []
        return StorageMetadata(
            row_count=int(row[0]) if row[0] is not None else None,
            size_bytes=int(row[1]) if row[1] is not None else None,
            cluster_columns=clusters,
            last_modified=str(row[3]) if row[3] else None,
            table_type=str(row[4]) if row[4] else None,
            description=str(row[5]) if row[5] else None,
        )

    def safe_sample(self, table_fqn: str, limit: int = 5) -> list[dict[str, Any]]:
        parts = validate_identifier_parts(table_fqn)
        ref = ".".join(f'"{p}"' for p in parts)
        safe_limit = max(1, min(int(limit), 20))
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {ref} LIMIT {safe_limit}")
            col_names = [d[0] for d in cur.description]
            rows = cur.fetchall()
        return [{col: str(val) if val is not None else None for col, val in zip(col_names, r)} for r in rows]

    def fetch_query_history(
        self,
        table_fqn: str,
        days: int = 30,
        limit: int = 500,
    ) -> tuple[list[str], str | None]:
        _, _, table = self._split_parts(table_fqn)
        safe_days = max(1, min(int(days), 90))
        safe_limit = max(1, min(int(limit), 1000))
        sql = f"""
            SELECT QUERY_TEXT
            FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
            WHERE START_TIME >= DATEADD('day', -{safe_days}, CURRENT_TIMESTAMP())
              AND EXECUTION_STATUS = 'SUCCESS'
              AND QUERY_TYPE = 'SELECT'
              AND UPPER(QUERY_TEXT) LIKE %s
            ORDER BY START_TIME DESC
            LIMIT {safe_limit}
        """
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(sql, (f"%{table}%",))
                return [str(r[0]) for r in cur.fetchall() if r[0]], None
        except Exception as exc:
            return [], f"ACCOUNT_USAGE.QUERY_HISTORY unavailable or permission denied: {exc}"

    def dry_run(self, sql: str) -> dict[str, Any]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(f"EXPLAIN USING TEXT {sql}")
            rows = cur.fetchall()
        return {"supported": True, "dialect": self.dialect, "valid": True, "plan_lines": len(rows)}
