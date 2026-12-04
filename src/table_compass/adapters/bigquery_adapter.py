"""Read-only Google BigQuery adapter for TableCompass ($0 tabledata previews + dry_run)."""

from __future__ import annotations

import os
from typing import Any

from table_compass.adapters.base import WarehouseAdapter, validate_identifier_parts
from table_compass.models import ColumnInfo, StorageMetadata


class BigQueryAdapter(WarehouseAdapter):
    """Read-only BigQuery adapter using ambient ADC / GOOGLE_APPLICATION_CREDENTIALS."""

    dialect = "bigquery"

    def _client(self) -> Any:
        try:
            from google.cloud import bigquery
        except ImportError as exc:
            raise RuntimeError(
                "BigQuery support requires optional dependency 'google-cloud-bigquery'. "
                "Install with: pip install 'table-compass[bigquery]'"
            ) from exc

        project = self.connection or os.environ.get("GOOGLE_CLOUD_PROJECT") or None
        return bigquery.Client(project=project)

    def _resolve_fqn(self, table_fqn: str, client: Any) -> str:
        parts = validate_identifier_parts(table_fqn)
        if len(parts) == 2 and client.project:
            return f"{client.project}.{parts[0]}.{parts[1]}"
        return ".".join(parts)

    def get_schema(self, table_fqn: str) -> list[ColumnInfo]:
        client = self._client()
        fqn = self._resolve_fqn(table_fqn, client)
        table = client.get_table(fqn)
        columns: list[ColumnInfo] = []
        for field in table.schema:
            columns.append(
                ColumnInfo(
                    name=field.name,
                    data_type=f"{field.field_type} ({field.mode})"
                    if field.mode == "REPEATED"
                    else field.field_type,
                    nullable=field.mode != "REQUIRED",
                    description=field.description,
                )
            )
        return columns

    def get_storage_meta(self, table_fqn: str) -> StorageMetadata:
        client = self._client()
        fqn = self._resolve_fqn(table_fqn, client)
        table = client.get_table(fqn)

        partitions: list[str] = []
        if table.time_partitioning:
            partitions.append(table.time_partitioning.field or "_PARTITIONTIME")
        elif table.range_partitioning:
            partitions.append(table.range_partitioning.field)

        clusters = list(table.clustering_fields or [])
        last_mod = table.modified.isoformat() if table.modified else None

        return StorageMetadata(
            row_count=int(table.num_rows) if table.num_rows is not None else None,
            size_bytes=int(table.num_bytes) if table.num_bytes is not None else None,
            partition_columns=partitions,
            cluster_columns=clusters,
            last_modified=last_mod,
            table_type=str(table.table_type) if table.table_type else None,
            description=table.description,
        )

    def safe_sample(self, table_fqn: str, limit: int = 5) -> list[dict[str, Any]]:
        """Use the $0 Tabledata API (list_rows) rather than running a billable SELECT query."""
        client = self._client()
        fqn = self._resolve_fqn(table_fqn, client)
        safe_limit = max(1, min(int(limit), 20))
        rows_iter = client.list_rows(fqn, max_results=safe_limit)
        return [{k: str(v) if v is not None else None for k, v in dict(row).items()} for row in rows_iter]

    def fetch_query_history(
        self,
        table_fqn: str,
        days: int = 30,
        limit: int = 500,
    ) -> tuple[list[str], str | None]:
        """Fetch time-bounded recent queries from INFORMATION_SCHEMA.JOBS_BY_PROJECT or JOBS_BY_USER."""
        from google.cloud import bigquery

        client = self._client()
        parts = validate_identifier_parts(table_fqn)
        tname = parts[-1].lower()
        region = os.environ.get("BIGQUERY_LOCATION", "region-us")
        safe_days = max(1, min(int(days), 90))
        safe_limit = max(1, min(int(limit), 1000))

        for view_name in ("JOBS_BY_PROJECT", "JOBS_BY_USER"):
            sql = f"""
                SELECT query
                FROM `{region}`.INFORMATION_SCHEMA.{view_name}
                WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
                  AND job_type = 'QUERY'
                  AND state = 'DONE'
                  AND error_result IS NULL
                  AND LOWER(query) LIKE @pattern
                ORDER BY creation_time DESC
                LIMIT @limit
            """
            cfg = bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("days", "INT64", safe_days),
                    bigquery.ScalarQueryParameter("pattern", "STRING", f"%{tname}%"),
                    bigquery.ScalarQueryParameter("limit", "INT64", safe_limit),
                ]
            )
            try:
                rows = client.query(sql, job_config=cfg).result()
                return [str(r["query"]) for r in rows if r["query"]], None
            except Exception:
                continue

        return [], "Permission denied or region mismatch on BigQuery INFORMATION_SCHEMA.JOBS."

    def dry_run(self, sql: str) -> dict[str, Any]:
        from google.cloud import bigquery

        client = self._client()
        cfg = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
        job = client.query(sql, job_config=cfg)
        bytes_processed = int(job.total_bytes_processed or 0)
        return {
            "supported": True,
            "dialect": self.dialect,
            "valid": True,
            "estimated_bytes": bytes_processed,
            "estimated_gb": round(bytes_processed / (1024**3), 4),
            "statement_type": job.statement_type,
        }
