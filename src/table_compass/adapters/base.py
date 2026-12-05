"""Abstract 6-method read-only WarehouseAdapter interface and factory."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any

from table_compass.models import ColumnInfo, StorageMetadata, TableMetadata, compute_schema_hash

_SAFE_IDENT_PART_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-$]*$")


def validate_identifier_parts(table_fqn: str) -> list[str]:
    """Split and validate a dot-separated SQL table identifier."""
    parts = [p.strip().strip("`\"'[]") for p in table_fqn.strip().split(".") if p.strip()]
    if not parts:
        raise ValueError(f"Empty table identifier: {table_fqn!r}")
    for part in parts:
        if not _SAFE_IDENT_PART_RE.match(part):
            raise ValueError(f"Unsafe or invalid SQL identifier segment: {part!r}")
    return parts


class WarehouseAdapter(ABC):
    """Thin, strictly read-only warehouse introspection interface."""

    dialect: str = "generic"

    def __init__(self, connection: str | None = None) -> None:
        self.connection = connection

    @abstractmethod
    def get_schema(self, table_fqn: str) -> list[ColumnInfo]:
        """Return ordered column names, types, nullability, and comments."""

    @abstractmethod
    def get_storage_meta(self, table_fqn: str) -> StorageMetadata:
        """Return row count, byte size, partitioning, clustering, and freshness."""

    @abstractmethod
    def safe_sample(self, table_fqn: str, limit: int = 5) -> list[dict[str, Any]]:
        """Return a cost-safe preview of up to `limit` rows."""

    def profile_columns(self, table_fqn: str, columns: list[ColumnInfo]) -> list[ColumnInfo]:
        """Optionally enrich columns with null %, approx_unique, min/max."""
        return columns

    def fetch_query_history(
        self,
        table_fqn: str,
        days: int = 30,
        limit: int = 500,
    ) -> tuple[list[str], str | None]:
        """Fetch recent historical SQL queries referencing `table_fqn`.

        Returns (queries, unavailable_reason). Never raises on permission denial.
        """
        return [], f"Query history mining is not supported for dialect '{self.dialect}'."

    def dry_run(self, sql: str) -> dict[str, Any]:
        """Validate a read-only SQL query and return cost/plan metadata if supported."""
        return {"supported": False, "dialect": self.dialect}

    def inspect_table(
        self,
        table_fqn: str,
        sample_limit: int = 5,
        include_profile: bool = True,
    ) -> TableMetadata:
        """Run full read-only table inspection using the 6-method interface."""
        warnings: list[str] = []
        columns = self.get_schema(table_fqn)
        storage = self.get_storage_meta(table_fqn)

        if include_profile and columns:
            try:
                columns = self.profile_columns(table_fqn, columns)
            except Exception as exc:
                warnings.append(f"Column profiling skipped: {exc}")

        sample_rows: list[dict[str, Any]] = []
        if sample_limit > 0:
            try:
                sample_rows = self.safe_sample(table_fqn, limit=sample_limit)
            except Exception as exc:
                warnings.append(f"Sample preview skipped: {exc}")

        return TableMetadata(
            table_fqn=table_fqn,
            dialect=self.dialect,
            columns=columns,
            storage=storage,
            sample_rows=sample_rows,
            schema_hash=compute_schema_hash(columns),
            warnings=warnings,
        )


def get_adapter(dialect: str, connection: str | None = None) -> WarehouseAdapter:
    """Instantiate a read-only warehouse adapter by dialect name."""
    norm = dialect.strip().lower()
    if norm in {"duckdb", "parquet", "csv"}:
        from table_compass.adapters.duckdb_adapter import DuckDBAdapter

        return DuckDBAdapter(connection=connection)
    if norm in {"postgres", "postgresql", "pg"}:
        from table_compass.adapters.postgres_adapter import PostgresAdapter

        return PostgresAdapter(connection=connection)
    if norm in {"bigquery", "bq"}:
        from table_compass.adapters.bigquery_adapter import BigQueryAdapter

        return BigQueryAdapter(connection=connection)
    if norm in {"snowflake", "sf"}:
        from table_compass.adapters.snowflake_adapter import SnowflakeAdapter

        return SnowflakeAdapter(connection=connection)
    raise ValueError(
        f"Unsupported dialect '{dialect}'. Supported dialects: duckdb, postgres, bigquery, snowflake. "
        "For other warehouses (ClickHouse, Databricks, Trino, Redshift), use BYO-MCP mode with mine_repo_usage."
    )
