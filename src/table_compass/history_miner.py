"""Optional warehouse query-history miner with local sqlglot aggregation (Layer 3)."""

from __future__ import annotations

from table_compass.adapters.base import get_adapter
from table_compass.models import HistoryDigest
from table_compass.sql_analyzer import SqlSnippet, analyze_sql_corpus


def mine_query_history(
    table_fqn: str,
    dialect: str,
    connection: str | None = None,
    days: int = 30,
    limit: int = 500,
) -> HistoryDigest:
    """Fetch bounded warehouse query history and summarize patterns locally via sqlglot.

    Never returns raw historical SQL statements—only aggregated join/filter/column statistics
    with sensitive literals redacted. Gracefully returns status='unavailable' on permission errors.
    """
    try:
        adapter = get_adapter(dialect=dialect, connection=connection)
        raw_queries, unavailable_reason = adapter.fetch_query_history(
            table_fqn=table_fqn,
            days=days,
            limit=limit,
        )
    except Exception as exc:
        return HistoryDigest(
            table_fqn=table_fqn,
            dialect=dialect,
            status="unavailable",
            reason=str(exc),
            days_looked_back=days,
        )

    if unavailable_reason:
        return HistoryDigest(
            table_fqn=table_fqn,
            dialect=dialect,
            status="unavailable",
            reason=unavailable_reason,
            days_looked_back=days,
        )

    if not raw_queries:
        return HistoryDigest(
            table_fqn=table_fqn,
            dialect=dialect,
            status="empty",
            reason=f"No successful queries referencing '{table_fqn}' found in the last {days} days.",
            days_looked_back=days,
        )

    snippets = [
        SqlSnippet(sql=q, source=f"query_history#{idx + 1}", dialect=adapter.dialect)
        for idx, q in enumerate(raw_queries)
    ]
    analysis = analyze_sql_corpus(snippets, target_table=table_fqn, redact_sensitive=True)

    return HistoryDigest(
        table_fqn=table_fqn,
        dialect=adapter.dialect,
        status="ok",
        days_looked_back=days,
        queries_analyzed=analysis.matching_queries,
        joins=analysis.joins,
        filters=analysis.filters,
        dedup_patterns=analysis.dedup_patterns,
        column_usage=analysis.column_usage,
    )
