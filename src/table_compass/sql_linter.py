"""Pre-SQL AST guardrail & Table Dossier linter for TableCompass.

Statically checks candidate SQL queries via sqlglot against cached Table Dossiers
(with graceful fallback to live local repo mining and optional warehouse metadata)
to catch silent analytical bugs before execution:
  - Non-read-only DDL/DML statements (read-only firewall)
  - Unbounded SELECT * without LIMIT
  - Missing mandatory partition filters
  - Missing tribal WHERE filters (e.g. test accounts, cancelled orders)
  - Deprecated, unused, or high-null trap columns
  - Grain / fan-out aggregation traps (e.g. SUM(order_total_usd) on line items)
  - Non-canonical JOIN keys on known table pairs
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlglot import exp

from table_compass.adapters.base import get_adapter
from table_compass.dossier import (
    extract_dedup_partition_keys,
    extract_non_additive_hints,
    extract_null_filter_columns,
    parse_dossier_guardrails,
    resolve_dossier_path,
)
from table_compass.models import (
    LintFinding,
    LintReport,
    RepoUsageDigest,
    TableGuardrails,
    TableMetadata,
)
from table_compass.repo_miner import mine_repo_usage
from table_compass.sql_analyzer import (
    normalize_table_name,
    parse_sql_statements,
    preprocess_dbt_sql,
    table_basename,
    tables_match,
)

# Portable sqlglot expression tuples across sqlglot 25.x - 30.x+
def _exp_types(*names: str) -> tuple[type[exp.Expression], ...]:
    return tuple(cls for name in names if (cls := getattr(exp, name, None)) is not None)


_READ_ONLY_ROOT_TYPES = _exp_types(
    "Select",
    "Union",
    "Intersect",
    "Except",
    "SetOperation",
    "Subquery",
    "Values",
    "Describe",
    "Show",
    "Explain",
)

_WRITE_NODE_TYPES = _exp_types(
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Alter",
    "Create",
    "TruncateTable",
    "Merge",
    "Grant",
    "Revoke",
    "Copy",
    "LoadData",
    "Transaction",
    "Commit",
    "Rollback",
)

_READ_ONLY_COMMANDS = {"DESCRIBE", "DESC", "SHOW", "PRAGMA"}
_EXPLAIN_PREFIX_RE = re.compile(
    r"^\s*(?:ANALYZE\s+|VERBOSE\s+|\([^)]*\)\s*)*",
    re.IGNORECASE,
)
_TRAP_DOC_KEYWORDS = ("deprecated", "do not use", "don't use", "legacy", "obsolete")
_NON_ADDITIVE_DOC_KEYWORDS = (
    "do not sum",
    "don't sum",
    "never sum",
    "repeats across",
    "repeated across",
    "non-additive",
    "non additive",
    "double-count",
    "double count",
)
_ADDITIVE_ENTITY_CUES = (
    "total",
    "amount",
    "revenue",
    "value",
    "price",
    "subtotal",
    "spend",
    "cost",
    "gross",
)
_ROW_SCOPED_CUES = ("item", "line", "unit", "row", "qty", "quantity", "detail")


def _full_table_ident(table_expr: exp.Table) -> str:
    parts = [p for p in (table_expr.catalog, table_expr.db, table_expr.name) if p]
    return normalize_table_name(".".join(parts))


def _unwrap_statement(
    stmt: exp.Expression,
    preferred_dialect: str | None = None,
) -> tuple[exp.Expression, bool, str | None]:
    """Unwrap EXPLAIN commands and classify whether a statement is read-only.

    Returns (effective_stmt, is_write, write_reason).
    """
    if isinstance(stmt, exp.Command):
        cmd_name = str(stmt.this or "").strip().upper()
        if cmd_name == "EXPLAIN":
            raw_inner = ""
            if stmt.expression is not None:
                raw_inner = str(stmt.expression.this or stmt.expression.sql())
            is_analyze = bool(re.match(r"^\s*(?:\([^)]*\bANALYZE\b[^)]*\)|ANALYZE\b)", raw_inner, re.I))
            inner_sql = _EXPLAIN_PREFIX_RE.sub("", raw_inner).strip()
            inner_stmts = parse_sql_statements(inner_sql, preferred_dialect=preferred_dialect) if inner_sql else []
            if inner_stmts:
                inner_stmt, inner_write, inner_reason = _unwrap_statement(
                    inner_stmts[0], preferred_dialect=preferred_dialect
                )
                if inner_write:
                    return inner_stmt, True, f"EXPLAIN wraps non-read-only statement ({inner_reason})"
                if is_analyze:
                    return inner_stmt, False, None
                return inner_stmt, False, None
            return stmt, False, None

        if cmd_name in _READ_ONLY_COMMANDS:
            return stmt, False, None

        return stmt, True, f"Non-read-only command '{cmd_name or 'UNKNOWN'}'"

    # Check for any write/DDL node anywhere inside the AST
    if _WRITE_NODE_TYPES:
        for node in stmt.find_all(_WRITE_NODE_TYPES):
            return stmt, True, f"Statement contains write/DDL operation '{type(node).__name__.upper()}'"

    if not isinstance(stmt, _READ_ONLY_ROOT_TYPES):
        return stmt, True, f"Statement type '{type(stmt).__name__.upper()}' is not in the read-only allowlist"

    return stmt, False, None


def _guardrails_from_repo_digest(digest: RepoUsageDigest) -> TableGuardrails:
    """Build TableGuardrails from a live local repo mining digest."""
    guardrails = TableGuardrails(
        table_fqn=digest.table_name,
        source="repo_miner",
        required_filters=list(digest.filters),
        total_queries=digest.matching_queries,
        dedup_patterns=list(digest.dedup_patterns),
        canonical_joins=list(digest.joins),
        all_known_columns={c.lower() for c in digest.column_usage},
    )

    for dp in digest.dedup_patterns:
        for key in extract_dedup_partition_keys(dp.pattern):
            if key not in guardrails.dedup_partition_keys:
                guardrails.dedup_partition_keys.append(key)

    if digest.dbt_description:
        for col, reason in extract_non_additive_hints(digest.dbt_description).items():
            guardrails.non_additive_columns[col] = reason

    for col, desc in digest.dbt_column_descriptions.items():
        col_lower = table_basename(col)
        guardrails.all_known_columns.add(col_lower)
        desc_lower = desc.lower()
        if any(kw in desc_lower for kw in _TRAP_DOC_KEYWORDS):
            guardrails.trap_columns[col_lower] = desc
        if any(kw in desc_lower for kw in _NON_ADDITIVE_DOC_KEYWORDS):
            guardrails.non_additive_columns[col_lower] = desc

    return guardrails


def _merge_warehouse_metadata(
    guardrails: TableGuardrails,
    table_meta: TableMetadata,
    repo_col_usage: dict[str, int] | None = None,
) -> None:
    """Enrich guardrails with live warehouse storage & column profile signals."""
    for pcol in table_meta.storage.partition_columns:
        c = table_basename(pcol)
        if c and c not in guardrails.partition_columns:
            guardrails.partition_columns.append(c)

    if table_meta.storage.description:
        for col, reason in extract_non_additive_hints(table_meta.storage.description).items():
            guardrails.non_additive_columns.setdefault(col, reason)

    null_filter_cols = extract_null_filter_columns(guardrails.required_filters)

    for col in table_meta.columns:
        cname = col.name.lower()
        guardrails.all_known_columns.add(cname)
        reasons: list[str] = []
        if col.description:
            desc_lower = col.description.lower()
            if any(kw in desc_lower for kw in _TRAP_DOC_KEYWORDS):
                reasons.append(col.description)
            if any(kw in desc_lower for kw in _NON_ADDITIVE_DOC_KEYWORDS):
                guardrails.non_additive_columns.setdefault(cname, col.description)
        if col.null_pct is not None and col.null_pct >= 50.0 and cname not in null_filter_cols:
            reasons.append(f"High nulls ({col.null_pct:.1f}%)")
        if (
            repo_col_usage is not None
            and guardrails.total_queries >= 2
            and repo_col_usage.get(cname, 0) == 0
        ):
            reasons.append("Unused in observed queries")
        if reasons and cname not in guardrails.trap_columns:
            guardrails.trap_columns[cname] = "; ".join(reasons)


def _load_guardrails_for_table(
    table_fqn: str,
    repo_path: Path,
    dialect: str | None = None,
    connection: str | None = None,
    fallback_to_repo: bool = True,
) -> tuple[TableGuardrails | None, str]:
    """Load guardrails for `table_fqn` via cached dossier -> repo miner -> optional warehouse."""
    resolved_dossier = resolve_dossier_path(table_fqn, repo_path=repo_path)
    if resolved_dossier is not None:
        try:
            rel_label = str(resolved_dossier.relative_to(repo_path))
        except ValueError:
            rel_label = str(resolved_dossier)
        source_label = f"dossier:{rel_label}"
        markdown = resolved_dossier.read_text(encoding="utf-8", errors="ignore")
        guardrails = parse_dossier_guardrails(markdown, table_fqn=table_fqn, source=source_label)
        return guardrails, source_label

    guardrails: TableGuardrails | None = None
    repo_col_usage: dict[str, int] | None = None
    source_used = "none"

    if fallback_to_repo and repo_path.exists():
        digest = mine_repo_usage(table_name=table_fqn, repo_path=repo_path)
        has_signal = bool(
            digest.matching_queries
            or digest.filters
            or digest.dedup_patterns
            or digest.joins
            or digest.dbt_description
            or digest.dbt_column_descriptions
        )
        if has_signal:
            guardrails = _guardrails_from_repo_digest(digest)
            repo_col_usage = {k.lower(): v for k, v in digest.column_usage.items()}
            source_used = "repo_miner"

    if dialect and connection:
        try:
            adapter = get_adapter(dialect=dialect, connection=connection)
            meta = adapter.inspect_table(
                table_fqn=table_fqn,
                sample_limit=0,
                include_profile=True,
            )
            if guardrails is None:
                guardrails = TableGuardrails(table_fqn=table_fqn, source="warehouse_metadata")
                source_used = "warehouse_metadata"
            else:
                source_used = f"{source_used}+warehouse_metadata"
                guardrails.source = source_used
            _merge_warehouse_metadata(guardrails, meta, repo_col_usage=repo_col_usage)
        except Exception:
            # Never fail static linting if live warehouse is unreachable or table isn't found
            pass

    return guardrails, source_used


def _extract_cte_names(stmt: exp.Expression) -> set[str]:
    return {cte.alias.lower() for cte in stmt.find_all(exp.CTE) if cte.alias}


def _select_has_dedup(select_node: exp.Select) -> bool:
    """Return True if a SELECT directly applies QUALIFY, ROW_NUMBER, or DISTINCT ON."""
    if select_node.args.get("qualify") is not None:
        return True
    distinct = select_node.args.get("distinct")
    if isinstance(distinct, exp.Distinct) and distinct.args.get("on") is not None:
        return True
    for window in select_node.find_all(exp.Window):
        # Make sure the window belongs to this SELECT (not a nested subquery)
        if window.find_ancestor(exp.Select) is select_node:
            if isinstance(window.this, (exp.RowNumber, exp.Anonymous)):
                if "ROW_NUMBER" in window.this.sql().upper():
                    return True
    return False


def _has_enclosing_limit(node: exp.Expression) -> bool:
    """Return True if `node` or an enclosing query has a LIMIT clause."""
    cur: exp.Expression | None = node
    while cur is not None:
        if cur.args.get("limit") is not None:
            return True
        cur = cur.parent
    return False


def _check_select_star(stmt: exp.Expression, cte_names: set[str]) -> list[LintFinding]:
    """Flag unbounded SELECT * / SELECT t.* from physical tables without LIMIT."""
    findings: list[LintFinding] = []
    seen_tables: set[str] = set()

    for select in stmt.find_all(exp.Select):
        # EXISTS (SELECT * FROM ...) short-circuits and is standard SQL
        if select.find_ancestor(exp.Exists) is not None:
            continue

        has_star_projection = False
        for proj in select.expressions:
            if isinstance(proj, exp.Star):
                has_star_projection = True
                break
            if isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
                has_star_projection = True
                break

        if not has_star_projection:
            continue

        if _has_enclosing_limit(select):
            continue

        # Identify physical tables directly in this SELECT's FROM / JOIN
        direct_tables: list[str] = []
        for tbl in select.find_all(exp.Table):
            if tbl.find_ancestor(exp.Select) is not select:
                continue
            if tbl.name and tbl.name.lower() not in cte_names:
                direct_tables.append(_full_table_ident(tbl))

        if not direct_tables:
            continue

        tbl_label = direct_tables[0]
        if tbl_label in seen_tables:
            continue
        seen_tables.add(tbl_label)

        findings.append(
            LintFinding(
                code="SELECT_STAR_UNBOUNDED",
                severity="warning",
                table=tbl_label,
                message=(
                    f"Unbounded `SELECT *` on `{tbl_label}` without a `LIMIT` clause can scan "
                    "unnecessary columns and bloat query cost/context."
                ),
                suggestion="Select only the required columns explicitly, or add a `LIMIT` for previews.",
                source="sqlglot_ast",
            )
        )
    return findings


def _extract_predicate_columns(predicate_sql: str, dialect: str | None = None) -> set[str]:
    """Extract normalized column basenames referenced in a filter predicate string."""
    cols: set[str] = set()
    stmts = parse_sql_statements(f"SELECT 1 WHERE {predicate_sql}", preferred_dialect=dialect)
    for st in stmts:
        for col in st.find_all(exp.Column):
            if col.name and col.name != "*":
                cols.add(col.name.lower())
    return cols


def _extract_join_column_pairs(condition_sql: str, dialect: str | None = None) -> set[tuple[str, str]]:
    """Extract normalized (table_basename, col_name) pairs from a JOIN ON condition."""
    pairs: set[tuple[str, str]] = set()
    stmts = parse_sql_statements(f"SELECT 1 WHERE {condition_sql}", preferred_dialect=dialect)
    for st in stmts:
        for col in st.find_all(exp.Column):
            if col.name and col.name != "*":
                tbase = table_basename(col.table) if col.table else ""
                pairs.add((tbase, col.name.lower()))
    return pairs


def _is_entity_level_trap_column(col_name: str, dedup_keys: list[str]) -> str | None:
    """Heuristic: detect parent-entity total columns (e.g. order_total_usd when dedup key is order_id)."""
    c = col_name.lower()
    if any(cue in c for cue in _ROW_SCOPED_CUES):
        return None
    if not any(cue in c for cue in _ADDITIVE_ENTITY_CUES):
        return None

    for key in dedup_keys:
        if key.endswith("_id") and len(key) > 3:
            entity = key[:-3]  # e.g. "order_id" -> "order"
            if c.startswith(f"{entity}_"):
                return (
                    f"`{col_name}` looks like a `{entity}`-level metric that may repeat across rows "
                    f"(observed deduplication uses `PARTITION BY {key}`)."
                )
    return None


def _check_table_guardrails_in_statement(
    stmt: exp.Expression,
    table_fqn: str,
    guardrails: TableGuardrails,
    cte_names: set[str],
    dialect: str | None = None,
    min_filter_ratio: float = 0.5,
    min_filter_count: int = 2,
) -> list[LintFinding]:
    """Run dossier/repo guardrails for a single physical table referenced in `stmt`."""
    findings: list[LintFinding] = []
    target_base = table_basename(table_fqn)

    # 1. Build statement-wide alias map & locate target aliases
    tables_in_stmt = [
        t for t in stmt.find_all(exp.Table) if t.name and t.name.lower() not in cte_names
    ]
    alias_map: dict[str, str] = {}
    target_aliases: set[str] = set()
    for t in tables_in_stmt:
        fqn = _full_table_ident(t)
        base = table_basename(fqn)
        alias = t.alias.lower() if t.alias else base
        alias_map[alias] = fqn
        alias_map[base] = fqn
        if tables_match(fqn, table_fqn):
            target_aliases.add(alias)
            target_aliases.add(base)

    if not target_aliases:
        return findings

    distinct_physical_bases = {table_basename(_full_table_ident(t)) for t in tables_in_stmt}
    single_table_query = len(distinct_physical_bases) == 1

    # 2. Track CTEs that read from `table_fqn` (and whether they deduplicate or filter it)
    deduped_ctes: set[str] = set()
    passthrough_ctes: set[str] = set()
    for cte in stmt.find_all(exp.CTE):
        if not cte.alias:
            continue
        cte_alias = cte.alias.lower()
        cte_tables = [
            t for t in cte.this.find_all(exp.Table) if t.name and t.name.lower() not in cte_names
        ]
        if any(tables_match(_full_table_ident(t), table_fqn) for t in cte_tables):
            passthrough_ctes.add(cte_alias)
            for sel in cte.this.find_all(exp.Select):
                if _select_has_dedup(sel):
                    deduped_ctes.add(cte_alias)
                    break

    # 3. Collect filtered columns & all referenced columns belonging to `table_fqn`
    filtered_cols: set[str] = set()
    referenced_cols: set[str] = set()

    def _col_belongs_to_target(col: exp.Column, scope_select: exp.Select | None) -> bool:
        col_tbl = col.table.lower() if col.table else ""
        if col_tbl:
            return col_tbl in target_aliases or col_tbl in passthrough_ctes
        if single_table_query:
            return True
        # In multi-table queries, check if this SELECT only reads from target/passthrough CTE
        if scope_select is not None:
            scope_tables = [
                t
                for t in scope_select.find_all(exp.Table)
                if t.find_ancestor(exp.Select) is scope_select and t.name
            ]
            if len(scope_tables) == 1:
                t0 = scope_tables[0]
                t0_name = t0.name.lower()
                if t0_name in passthrough_ctes or tables_match(_full_table_ident(t0), table_fqn):
                    return True
        # Fall back to known schema columns of this table if unambiguous
        return col.name.lower() in guardrails.all_known_columns

    for col in stmt.find_all(exp.Column):
        if not col.name or col.name == "*":
            continue
        scope_sel = col.find_ancestor(exp.Select)
        if _col_belongs_to_target(col, scope_sel):
            referenced_cols.add(col.name.lower())

    for filter_root in (*stmt.find_all(exp.Where), *stmt.find_all(exp.Having)):
        scope_sel = filter_root.find_ancestor(exp.Select)
        for col in filter_root.find_all(exp.Column):
            if col.name and col.name != "*" and _col_belongs_to_target(col, scope_sel):
                filtered_cols.add(col.name.lower())

    for join in stmt.find_all(exp.Join):
        on_expr = join.args.get("on")
        if on_expr is not None:
            scope_sel = join.find_ancestor(exp.Select)
            # Only treat literal/predicate filters in ON (e.g. AND t.is_internal_test = FALSE) as filters
            for col in on_expr.find_all(exp.Column):
                parent = col.parent
                # Exclude simple column-to-column join equality from counting as a partition/tribal filter
                if isinstance(parent, exp.EQ) and isinstance(parent.this, exp.Column) and isinstance(parent.expression, exp.Column):
                    continue
                if col.name and col.name != "*" and _col_belongs_to_target(col, scope_sel):
                    filtered_cols.add(col.name.lower())

    # 4. Rule: MISSING_PARTITION_FILTER (error)
    partition_cols_lower = [c.lower() for c in guardrails.partition_columns]
    if partition_cols_lower and not (set(partition_cols_lower) & filtered_cols):
        cols_display = ", ".join(f"`{c}`" for c in guardrails.partition_columns)
        findings.append(
            LintFinding(
                code="MISSING_PARTITION_FILTER",
                severity="error",
                table=table_fqn,
                message=(
                    f"Query reads partitioned table `{table_fqn}` without filtering on partition "
                    f"column(s) {cols_display}."
                ),
                suggestion=f"Add a `WHERE` filter on `{guardrails.partition_columns[0]}` to avoid a full table scan.",
                source=guardrails.source,
            )
        )

    # 5. Rule: MISSING_TRIBAL_FILTER (warning)
    reported_filter_cols: set[str] = set()
    for fp in guardrails.required_filters:
        is_pinned = fp.count >= 999
        if not is_pinned:
            if fp.count < min_filter_count:
                continue
            if guardrails.total_queries > 0 and (fp.count / guardrails.total_queries) < min_filter_ratio:
                continue

        pred_cols = _extract_predicate_columns(fp.predicate, dialect=dialect)
        if not pred_cols:
            continue
        # Avoid double-reporting partition columns already checked above
        if pred_cols.issubset(set(partition_cols_lower)):
            continue
        if pred_cols & filtered_cols:
            continue
        if pred_cols.issubset(reported_filter_cols):
            continue

        reported_filter_cols.update(pred_cols)
        freq_note = (
            "required by dossier"
            if is_pinned
            else (
                f"seen in {fp.count}/{guardrails.total_queries} queries"
                if guardrails.total_queries
                else f"seen {fp.count}×"
            )
        )
        findings.append(
            LintFinding(
                code="MISSING_TRIBAL_FILTER",
                severity="warning",
                table=table_fqn,
                message=(
                    f"Missing recurring tribal filter on `{table_fqn}`: `{fp.predicate}` ({freq_note})."
                ),
                suggestion=f"Add `WHERE {fp.predicate}` (or verify that including filtered rows is intentional).",
                source=guardrails.source,
            )
        )

    # 6. Rule: DEPRECATED_OR_TRAP_COLUMN (warning)
    for col_name in sorted(referenced_cols):
        if col_name in guardrails.trap_columns:
            reason = guardrails.trap_columns[col_name]
            findings.append(
                LintFinding(
                    code="DEPRECATED_OR_TRAP_COLUMN",
                    severity="warning",
                    table=table_fqn,
                    message=f"Column `{table_fqn}.{col_name}` is flagged as a trap/deprecated column: {reason.rstrip('.')}.",
                    suggestion=f"Check the Table Dossier for `{table_fqn}` and verify whether a canonical replacement column should be used.",
                    source=guardrails.source,
                )
            )

    # 7. Rule: GRAIN_FANOUT_RISK (warning)
    if guardrails.non_additive_columns or guardrails.dedup_partition_keys:
        reported_grain_cols: set[str] = set()
        for sel in stmt.find_all(exp.Select):
            # If this SELECT directly deduplicates rows, aggregations inside a downstream CTE are safe
            if _select_has_dedup(sel):
                continue

            # Determine if this SELECT reads directly from `table_fqn` or from an UN-deduped CTE
            sel_direct_tables = [
                t
                for t in sel.find_all(exp.Table)
                if t.find_ancestor(exp.Select) is sel and t.name
            ]
            reads_deduped_cte = any(t.name.lower() in deduped_ctes for t in sel_direct_tables)
            reads_target_raw = any(
                (t.name.lower() not in cte_names and tables_match(_full_table_ident(t), table_fqn))
                or (t.name.lower() in passthrough_ctes and t.name.lower() not in deduped_ctes)
                for t in sel_direct_tables
            )
            if reads_deduped_cte or not reads_target_raw:
                continue

            # Check SUM / AVG / COUNT expressions belonging directly to this SELECT
            for agg in sel.find_all((exp.Sum, exp.Avg, exp.Count)):
                if agg.find_ancestor(exp.Select) is not sel:
                    continue

                if isinstance(agg, exp.Count):
                    # COUNT(DISTINCT col) and COUNT(*) are not flagged as duplicate-key counts
                    if isinstance(agg.this, (exp.Distinct, exp.Star)):
                        continue
                    if isinstance(agg.this, exp.Column) and _col_belongs_to_target(agg.this, sel):
                        cname = agg.this.name.lower()
                        if cname in guardrails.dedup_partition_keys and cname not in reported_grain_cols:
                            reported_grain_cols.add(cname)
                            findings.append(
                                LintFinding(
                                    code="GRAIN_FANOUT_RISK",
                                    severity="warning",
                                    table=table_fqn,
                                    message=(
                                        f"`COUNT({agg.this.sql()})` on `{table_fqn}` may double-count "
                                        f"entities because `{cname}` repeats across rows (seen in deduplication idioms)."
                                    ),
                                    suggestion=f"Use `COUNT(DISTINCT {cname})` or deduplicate `{table_fqn}` by `{cname}` first.",
                                    source=guardrails.source,
                                )
                            )
                    continue

                # SUM(...) / AVG(...)
                for col in agg.find_all(exp.Column):
                    if not col.name or not _col_belongs_to_target(col, sel):
                        continue
                    cname = col.name.lower()
                    if cname in reported_grain_cols:
                        continue

                    explicit_reason = guardrails.non_additive_columns.get(cname)
                    heuristic_reason = (
                        _is_entity_level_trap_column(cname, guardrails.dedup_partition_keys)
                        if not explicit_reason
                        else None
                    )
                    reason = explicit_reason or heuristic_reason
                    if reason:
                        reported_grain_cols.add(cname)
                        dedup_hint = (
                            f"Deduplicate `{table_fqn}` first (e.g. `{guardrails.dedup_patterns[0].pattern}`)"
                            if guardrails.dedup_patterns
                            else f"Deduplicate `{table_fqn}` to entity grain or aggregate an item-level metric instead"
                        )
                        findings.append(
                            LintFinding(
                                code="GRAIN_FANOUT_RISK",
                                severity="warning",
                                table=table_fqn,
                                message=(
                                    f"Grain/fan-out risk: `{agg.sql()}` aggregates `{cname}` on `{table_fqn}` "
                                    f"without deduplicating first. {reason}"
                                ),
                                suggestion=dedup_hint,
                                source=guardrails.source,
                            )
                        )

    # 8. Rule: UNVERIFIED_JOIN (info) — only when canonical joins for that exact table pair exist
    if guardrails.canonical_joins:
        canonical_by_peer: dict[str, list[tuple[str, set[tuple[str, str]]]]] = {}
        for cj in guardrails.canonical_joins:
            peer_base = table_basename(cj.target_table)
            pairs = _extract_join_column_pairs(cj.condition, dialect=dialect)
            if peer_base and pairs:
                canonical_by_peer.setdefault(peer_base, []).append((cj.condition, pairs))

        # Map passthrough CTE names and their aliases (e.g. `FROM dedup_orders AS d`) to target table
        join_alias_map = dict(alias_map)
        join_target_aliases = set(target_aliases)
        for tbl in stmt.find_all(exp.Table):
            if tbl.name and tbl.name.lower() in passthrough_ctes:
                cte_base = tbl.name.lower()
                cte_alias = tbl.alias.lower() if tbl.alias else cte_base
                join_alias_map[cte_base] = table_fqn
                join_alias_map[cte_alias] = table_fqn
                join_target_aliases.add(cte_base)
                join_target_aliases.add(cte_alias)

        for join in stmt.find_all(exp.Join):
            join_tbl = join.this
            on_expr = join.args.get("on")
            if not isinstance(join_tbl, exp.Table) or on_expr is None:
                continue
            join_fqn = _full_table_ident(join_tbl)
            join_base = table_basename(join_fqn)
            if join_base in cte_names and join_base not in passthrough_ctes:
                continue

            on_cols = list(on_expr.find_all(exp.Column))
            on_tables = {c.table.lower() for c in on_cols if c.table}
            involves_target = (
                tables_match(join_fqn, table_fqn)
                or join_base in passthrough_ctes
                or bool(on_tables & join_target_aliases)
            )
            if not involves_target:
                continue

            if tables_match(join_fqn, table_fqn) or join_base in passthrough_ctes:
                peer_candidates = [
                    table_basename(join_alias_map[a])
                    for a in on_tables
                    if a in join_alias_map and a not in join_target_aliases
                ]
                peer_base = peer_candidates[0] if peer_candidates else ""
            else:
                peer_base = join_base

            if not peer_base or peer_base not in canonical_by_peer:
                continue

            # Canonicalize aliases in query's ON clause to table basenames
            query_pairs: set[tuple[str, str]] = set()
            for col in on_cols:
                if not col.name or col.name == "*":
                    continue
                ctbl = col.table.lower() if col.table else ""
                resolved_base = table_basename(join_alias_map[ctbl]) if ctbl in join_alias_map else ctbl
                query_pairs.add((resolved_base, col.name.lower()))

            def _pair_matches(canon_pair: tuple[str, str]) -> bool:
                ctbl, ccol = canon_pair
                if not ctbl:
                    return any(qc == ccol for _, qc in query_pairs)
                return any((qt == ctbl or not qt) and qc == ccol for qt, qc in query_pairs)

            matches_canonical = any(
                all(_pair_matches(p) for p in pairs)
                for _, pairs in canonical_by_peer[peer_base]
            )
            if not matches_canonical:
                best_cond = canonical_by_peer[peer_base][0][0]
                findings.append(
                    LintFinding(
                        code="UNVERIFIED_JOIN",
                        severity="info",
                        table=table_fqn,
                        message=(
                            f"Join between `{target_base}` and `{peer_base}` uses `{on_expr.sql()}`, "
                            f"which differs from the canonical join observed in the codebase/dossier."
                        ),
                        suggestion=f"Verify join key against canonical join: `ON {best_cond}`.",
                        source=guardrails.source,
                    )
                )

    return findings


def lint_sql(
    sql: str,
    repo_path: str | Path = ".",
    dialect: str | None = None,
    connection: str | None = None,
    allow_writes: bool = False,
    strict: bool = False,
    min_filter_ratio: float = 0.5,
    min_filter_count: int = 2,
    fallback_to_repo: bool = True,
) -> LintReport:
    """Statically lint a SQL query against TableCompass dossiers, repo usage, and AST guardrails."""
    root = Path(repo_path).resolve()
    raw_sql = sql.strip()
    if not raw_sql:
        return LintReport(
            passed=False,
            dialect=dialect,
            findings=[
                LintFinding(
                    code="PARSE_ERROR",
                    severity="error",
                    message="Empty SQL input.",
                    source="sqlglot_ast",
                )
            ],
            summary={"error": 1, "warning": 0, "info": 0},
        )

    cleaned_sql = raw_sql
    if "{{" in raw_sql or "{%" in raw_sql:
        cleaned_sql, _ = preprocess_dbt_sql(raw_sql)

    statements = parse_sql_statements(cleaned_sql, preferred_dialect=dialect)
    if not statements:
        return LintReport(
            passed=False,
            dialect=dialect,
            findings=[
                LintFinding(
                    code="PARSE_ERROR",
                    severity="error",
                    message="Unable to parse SQL statement with sqlglot.",
                    suggestion="Check SQL syntax or pass an explicit `--dialect` (e.g. duckdb, bigquery, snowflake, postgres).",
                    source="sqlglot_ast",
                )
            ],
            summary={"error": 1, "warning": 0, "info": 0},
        )

    findings: list[LintFinding] = []
    effective_statements: list[exp.Expression] = []

    # 1. Read-only firewall check across every statement
    for stmt in statements:
        eff_stmt, is_write, write_reason = _unwrap_statement(stmt, preferred_dialect=dialect)
        if is_write and not allow_writes:
            findings.append(
                LintFinding(
                    code="WRITE_STATEMENT",
                    severity="error",
                    message=f"Blocked non-read-only SQL: {write_reason}.",
                    suggestion="Use a read-only SELECT query, or pass `allow_writes=True` if mutating statements are intended.",
                    source="sqlglot_ast",
                )
            )
            continue
        effective_statements.append(eff_stmt)

    # 2. Collect physical tables across read-only statements & load guardrails once per table
    tables_order: list[str] = []
    seen_table_norms: set[str] = set()
    stmt_ctes: list[set[str]] = []

    for stmt in effective_statements:
        cte_names = _extract_cte_names(stmt)
        stmt_ctes.append(cte_names)
        findings.extend(_check_select_star(stmt, cte_names=cte_names))
        for tbl in stmt.find_all(exp.Table):
            if not tbl.name or tbl.name.lower() in cte_names:
                continue
            fqn = _full_table_ident(tbl)
            if fqn and fqn not in seen_table_norms:
                seen_table_norms.add(fqn)
                tables_order.append(fqn)

    guardrails_by_table: dict[str, TableGuardrails | None] = {}
    dossiers_used: dict[str, str] = {}
    for table_fqn in tables_order:
        gr, src = _load_guardrails_for_table(
            table_fqn=table_fqn,
            repo_path=root,
            dialect=dialect,
            connection=connection,
            fallback_to_repo=fallback_to_repo,
        )
        guardrails_by_table[table_fqn] = gr
        dossiers_used[table_fqn] = src

    # 3. Apply table-scoped guardrails for each statement
    for stmt, cte_names in zip(effective_statements, stmt_ctes):
        for table_fqn in tables_order:
            gr = guardrails_by_table[table_fqn]
            if gr is None:
                continue
            findings.extend(
                _check_table_guardrails_in_statement(
                    stmt=stmt,
                    table_fqn=table_fqn,
                    guardrails=gr,
                    cte_names=cte_names,
                    dialect=dialect,
                    min_filter_ratio=min_filter_ratio,
                    min_filter_count=min_filter_count,
                )
            )

    summary = {"error": 0, "warning": 0, "info": 0}
    for f in findings:
        summary[f.severity] = summary.get(f.severity, 0) + 1

    passed = summary["error"] == 0 and (not strict or summary["warning"] == 0)

    return LintReport(
        passed=passed,
        dialect=dialect,
        tables_checked=tables_order,
        dossiers_used=dossiers_used,
        findings=findings,
        summary=summary,
    )


def format_lint_report(report: LintReport) -> str:
    """Format a LintReport as concise human-readable terminal output."""
    status_label = "PASS" if report.passed else "FAIL"
    lines = [
        f"TableCompass SQL Lint: {status_label} "
        f"({report.summary.get('error', 0)} errors, "
        f"{report.summary.get('warning', 0)} warnings, "
        f"{report.summary.get('info', 0)} info)"
    ]
    if report.tables_checked:
        sources = ", ".join(
            f"{t} [{report.dossiers_used.get(t, 'none')}]" for t in report.tables_checked
        )
        lines.append(f"Tables checked: {sources}")

    if not report.findings:
        lines.append("No guardrail issues detected.")
        return "\n".join(lines)

    lines.append("")
    for f in report.findings:
        sev = f.severity.upper()
        tbl = f" ({f.table})" if f.table else ""
        lines.append(f"[{sev}] {f.code}{tbl}: {f.message}")
        if f.suggestion:
            lines.append(f"  -> Fix: {f.suggestion}")
    return "\n".join(lines)
