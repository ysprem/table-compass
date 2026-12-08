"""Canonical data models for TableCompass."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ColumnInfo:
    name: str
    data_type: str
    nullable: bool | None = None
    description: str | None = None
    null_pct: float | None = None
    approx_unique: int | None = None
    min_value: str | None = None
    max_value: str | None = None


@dataclass
class StorageMetadata:
    row_count: int | None = None
    size_bytes: int | None = None
    partition_columns: list[str] = field(default_factory=list)
    cluster_columns: list[str] = field(default_factory=list)
    last_modified: str | None = None
    table_type: str | None = None
    description: str | None = None


@dataclass
class TableMetadata:
    table_fqn: str
    dialect: str
    columns: list[ColumnInfo] = field(default_factory=list)
    storage: StorageMetadata = field(default_factory=StorageMetadata)
    sample_rows: list[dict[str, Any]] = field(default_factory=list)
    schema_hash: str = ""
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.schema_hash and self.columns:
            self.schema_hash = compute_schema_hash(self.columns)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class JoinPattern:
    target_table: str
    join_type: str
    condition: str
    count: int = 1
    sources: list[str] = field(default_factory=list)


@dataclass
class FilterPattern:
    predicate: str
    count: int = 1
    sources: list[str] = field(default_factory=list)


@dataclass
class DeduplicationPattern:
    pattern: str
    count: int = 1
    sources: list[str] = field(default_factory=list)


@dataclass
class RepoUsageDigest:
    table_name: str
    repo_path: str
    files_scanned: int = 0
    matching_queries: int = 0
    definition_files: list[str] = field(default_factory=list)
    upstream_tables: list[str] = field(default_factory=list)
    downstream_models: list[str] = field(default_factory=list)
    joins: list[JoinPattern] = field(default_factory=list)
    filters: list[FilterPattern] = field(default_factory=list)
    dedup_patterns: list[DeduplicationPattern] = field(default_factory=list)
    column_usage: dict[str, int] = field(default_factory=dict)
    example_references: list[str] = field(default_factory=list)
    dbt_description: str | None = None
    dbt_column_descriptions: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HistoryDigest:
    table_fqn: str
    dialect: str
    status: str  # "ok", "unavailable", "empty"
    reason: str | None = None
    days_looked_back: int = 30
    queries_analyzed: int = 0
    joins: list[JoinPattern] = field(default_factory=list)
    filters: list[FilterPattern] = field(default_factory=list)
    dedup_patterns: list[DeduplicationPattern] = field(default_factory=list)
    column_usage: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DossierStatus:
    table_fqn: str
    status: str  # "fresh", "stale", "missing"
    dossier_path: str
    researched_at: str | None = None
    cached_schema_hash: str | None = None
    live_schema_hash: str | None = None
    reason: str | None = None
    content: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TableGuardrails:
    """Structured pre-SQL guardrails extracted from a dossier, repo digest, or warehouse metadata."""

    table_fqn: str
    source: str  # e.g. "dossier:.table-compass/tables/order_line_items.md", "repo_miner", "warehouse_metadata"
    partition_columns: list[str] = field(default_factory=list)
    required_filters: list[FilterPattern] = field(default_factory=list)
    total_queries: int = 0
    dedup_patterns: list[DeduplicationPattern] = field(default_factory=list)
    dedup_partition_keys: list[str] = field(default_factory=list)
    canonical_joins: list[JoinPattern] = field(default_factory=list)
    trap_columns: dict[str, str] = field(default_factory=dict)  # col_lower -> reason
    non_additive_columns: dict[str, str] = field(default_factory=dict)  # col_lower -> reason
    all_known_columns: set[str] = field(default_factory=set)


@dataclass
class LintFinding:
    """Single pre-SQL guardrail finding emitted by lint_sql."""

    code: str
    severity: str  # "error", "warning", "info"
    message: str
    table: str | None = None
    suggestion: str | None = None
    source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LintReport:
    """Structured result from TableCompass pre-SQL guardrail linting."""

    passed: bool
    dialect: str | None = None
    tables_checked: list[str] = field(default_factory=list)
    dossiers_used: dict[str, str] = field(default_factory=dict)
    findings: list[LintFinding] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=lambda: {"error": 0, "warning": 0, "info": 0})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_schema_hash(columns: list[ColumnInfo]) -> str:
    """Compute a deterministic short hash over column names and normalized types."""
    normalized = [
        {"name": c.name.lower(), "type": c.data_type.upper().strip()}
        for c in sorted(columns, key=lambda col: col.name.lower())
    ]
    payload = json.dumps(normalized, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]
