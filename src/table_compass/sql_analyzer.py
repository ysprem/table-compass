"""Multi-dialect SQL AST analyzer powered by sqlglot.

Extracts canonical join predicates, recurring WHERE/QUALIFY filters,
deduplication patterns, and column usage counts from SQL corpora
(local repo files or warehouse query history) without sending raw SQL
to the LLM context window.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import sqlglot
from sqlglot import exp

from table_compass.models import DeduplicationPattern, FilterPattern, JoinPattern

FALLBACK_DIALECTS: tuple[str | None, ...] = (
    "duckdb",
    "bigquery",
    "snowflake",
    "postgres",
    "databricks",
    None,
)

# Regexes for lightweight dbt Jinja normalization prior to sqlglot parsing
_DBT_CONFIG_RE = re.compile(r"\{\{\s*config\s*\(.*?\)\s*\}\}", re.DOTALL | re.IGNORECASE)
_DBT_REF_RE = re.compile(
    r"\{\{\s*ref\s*\(\s*(?:['\"][^'\"]+['\"]\s*,\s*)?['\"]([^'\"]+)['\"]\s*\)\s*\}\}",
    re.IGNORECASE,
)
_DBT_SOURCE_RE = re.compile(
    r"\{\{\s*source\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}",
    re.IGNORECASE,
)
_JINJA_COMMENT_RE = re.compile(r"\{#.*?#\}", re.DOTALL)
_JINJA_BLOCK_RE = re.compile(r"\{%-?.*?-?%\}", re.DOTALL)
_JINJA_EXPR_RE = re.compile(r"\{\{.*?\}\}", re.DOTALL)

# Sensitive-literal redaction for query history summaries
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SQL_HINT_RE = re.compile(r"\b(SELECT|WITH|FROM|JOIN)\b", re.IGNORECASE)


@dataclass
class SqlSnippet:
    sql: str
    source: str
    dialect: str | None = None


@dataclass
class CorpusAnalysis:
    matching_queries: int = 0
    joins: list[JoinPattern] = field(default_factory=list)
    filters: list[FilterPattern] = field(default_factory=list)
    dedup_patterns: list[DeduplicationPattern] = field(default_factory=list)
    column_usage: dict[str, int] = field(default_factory=dict)
    example_references: list[str] = field(default_factory=list)
    upstream_tables: list[str] = field(default_factory=list)


def normalize_table_name(name: str) -> str:
    """Normalize a table identifier by stripping quotes and lowercasing."""
    cleaned = name.strip().strip("`\"'[]")
    parts = [p.strip().strip("`\"'[]").lower() for p in cleaned.split(".") if p.strip()]
    return ".".join(parts)


def table_basename(name: str) -> str:
    """Return the final table name segment (e.g., prod.analytics.orders -> orders)."""
    norm = normalize_table_name(name)
    return norm.split(".")[-1] if norm else ""


def tables_match(candidate: str, target: str) -> bool:
    """Check whether a referenced table matches the target FQN or basename."""
    cand_norm = normalize_table_name(candidate)
    targ_norm = normalize_table_name(target)
    if not cand_norm or not targ_norm:
        return False
    if cand_norm == targ_norm:
        return True
    if cand_norm.endswith("." + targ_norm) or targ_norm.endswith("." + cand_norm):
        return True
    return table_basename(cand_norm) == table_basename(targ_norm)


def preprocess_dbt_sql(sql: str) -> tuple[str, list[str]]:
    """Convert dbt Jinja ref()/source() calls into plain SQL identifiers.

    Returns (cleaned_sql, referenced_models_or_sources).
    """
    refs: list[str] = []
    text = _JINJA_COMMENT_RE.sub(" ", sql)
    text = _DBT_CONFIG_RE.sub(" ", text)

    def _replace_ref(match: re.Match[str]) -> str:
        model = match.group(1)
        refs.append(model)
        return model

    def _replace_source(match: re.Match[str]) -> str:
        src_name, tbl_name = match.group(1), match.group(2)
        fqn = f"{src_name}.{tbl_name}"
        refs.append(fqn)
        return fqn

    text = _DBT_REF_RE.sub(_replace_ref, text)
    text = _DBT_SOURCE_RE.sub(_replace_source, text)
    text = _JINJA_BLOCK_RE.sub(" ", text)
    text = _JINJA_EXPR_RE.sub(" 'jinja_expr' ", text)
    return text, refs


def parse_sql_statements(sql: str, preferred_dialect: str | None = None) -> list[exp.Expression]:
    """Parse one or more SQL statements with multi-dialect fallback."""
    dialects: list[str | None] = []
    if preferred_dialect:
        dialects.append(preferred_dialect)
    for d in FALLBACK_DIALECTS:
        if d not in dialects:
            dialects.append(d)

    for dialect in dialects:
        try:
            parsed = sqlglot.parse(sql, read=dialect)
            valid = [stmt for stmt in parsed if stmt is not None]
            if valid:
                return valid
        except Exception:
            continue
    return []


def extract_sql_from_file(path: Path) -> list[SqlSnippet]:
    """Extract SQL snippets from .sql, .py, .ipynb, or .lkml files."""
    suffix = path.suffix.lower()
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    if suffix == ".sql":
        cleaned, _ = preprocess_dbt_sql(raw)
        return [SqlSnippet(sql=cleaned, source=str(path))]

    if suffix == ".py":
        return _extract_sql_from_python(raw, str(path))

    if suffix == ".ipynb":
        return _extract_sql_from_notebook(raw, str(path))

    if suffix == ".lkml":
        return _extract_sql_from_lookml(raw, str(path))

    return []


def _extract_sql_from_python(source_code: str, path_str: str) -> list[SqlSnippet]:
    snippets: list[SqlSnippet] = []
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return snippets

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if len(val) >= 15 and _SQL_HINT_RE.search(val) and "from" in val.lower():
                lineno = getattr(node, "lineno", 1)
                cleaned, _ = preprocess_dbt_sql(val)
                snippets.append(SqlSnippet(sql=cleaned, source=f"{path_str}:{lineno}"))
    return snippets


def _extract_sql_from_notebook(raw_json: str, path_str: str) -> list[SqlSnippet]:
    snippets: list[SqlSnippet] = []
    try:
        nb = json.loads(raw_json)
    except json.JSONDecodeError:
        return snippets

    for idx, cell in enumerate(nb.get("cells", [])):
        if cell.get("cell_type") != "code":
            continue
        code = "".join(cell.get("source", []))
        if not code.strip():
            continue
        first_line = code.lstrip().splitlines()[0] if code.lstrip() else ""
        if first_line.startswith("%%sql") or first_line.startswith("%sql"):
            body = "\n".join(code.lstrip().splitlines()[1:])
            cleaned, _ = preprocess_dbt_sql(body)
            snippets.append(SqlSnippet(sql=cleaned, source=f"{path_str}#cell-{idx + 1}"))
        else:
            snippets.extend(_extract_sql_from_python(code, f"{path_str}#cell-{idx + 1}"))
    return snippets


def _extract_sql_from_lookml(raw_lkml: str, path_str: str) -> list[SqlSnippet]:
    snippets: list[SqlSnippet] = []
    for match in re.finditer(r"sql\s*:\s*(.*?);;", raw_lkml, re.DOTALL | re.IGNORECASE):
        body = match.group(1).strip()
        if _SQL_HINT_RE.search(body) and "from" in body.lower():
            # Strip LookML ${...} references safely
            cleaned = re.sub(r"\$\{([^}]+)\}", r"\1", body)
            line_no = raw_lkml[: match.start()].count("\n") + 1
            snippets.append(SqlSnippet(sql=cleaned, source=f"{path_str}:{line_no}"))
    return snippets


def _full_table_ident(table_expr: exp.Table) -> str:
    parts = [p for p in (table_expr.catalog, table_expr.db, table_expr.name) if p]
    return normalize_table_name(".".join(parts))


def _split_and_predicates(expr: exp.Expression) -> list[exp.Expression]:
    """Flatten top-level AND trees into individual filter predicates."""
    if isinstance(expr, exp.And):
        return _split_and_predicates(expr.this) + _split_and_predicates(expr.expression)
    if isinstance(expr, exp.Paren):
        return _split_and_predicates(expr.this)
    return [expr]


def _canonicalize_expression(
    expr: exp.Expression,
    alias_map: dict[str, str],
    redact_sensitive: bool = False,
    default_table: str | None = None,
) -> str:
    """Rewrite table aliases to canonical table basenames and normalize SQL."""
    cloned = expr.copy()

    for col in cloned.find_all(exp.Column):
        tbl = col.table.lower() if col.table else ""
        if tbl and tbl in alias_map:
            col.set("table", exp.to_identifier(table_basename(alias_map[tbl])))
        elif not tbl and default_table and col.name and col.name != "*":
            col.set("table", exp.to_identifier(default_table))

    if redact_sensitive:
        for lit in cloned.find_all(exp.Literal):
            if lit.is_string:
                val = str(lit.this)
                if len(val) > 28 or _EMAIL_RE.search(val) or _UUID_RE.match(val):
                    lit.set("this", "<REDACTED>")

    return cloned.sql(dialect="duckdb")


def _extract_cte_names(stmt: exp.Expression) -> set[str]:
    names: set[str] = set()
    for cte in stmt.find_all(exp.CTE):
        if cte.alias:
            names.add(cte.alias.lower())
    return names


def _resolve_passthrough_ctes(stmt: exp.Expression, cte_names: set[str]) -> dict[str, str]:
    """Map single-source (dedup/filter/projection) CTE names to their underlying table FQN.

    Resolves transitively in declaration order so chained CTEs also propagate cleanly,
    while skipping multi-table joined CTEs to avoid misattributing peer-table columns.
    """
    cte_to_fqn: dict[str, str] = {}
    for cte in stmt.find_all(exp.CTE):
        if not cte.alias or cte.this is None:
            continue
        cte_alias = cte.alias.lower()
        underlying_fqns: set[str] = set()
        ambiguous = False
        for tbl in cte.this.find_all(exp.Table):
            if not tbl.name:
                continue
            tname_lower = tbl.name.lower()
            if tname_lower in cte_names:
                if tname_lower in cte_to_fqn:
                    underlying_fqns.add(cte_to_fqn[tname_lower])
                else:
                    ambiguous = True
                    break
            else:
                underlying_fqns.add(_full_table_ident(tbl))
        if not ambiguous and len(underlying_fqns) == 1:
            cte_to_fqn[cte_alias] = next(iter(underlying_fqns))
    return cte_to_fqn


def analyze_sql_corpus(
    snippets: Iterable[SqlSnippet],
    target_table: str,
    redact_sensitive: bool = False,
) -> CorpusAnalysis:
    """Analyze a collection of SQL snippets for usage patterns of `target_table`."""
    target_base = table_basename(target_table)
    analysis = CorpusAnalysis()

    join_counts: Counter[tuple[str, str, str]] = Counter()
    join_sources: dict[tuple[str, str, str], list[str]] = defaultdict(list)

    filter_counts: Counter[str] = Counter()
    filter_sources: dict[str, list[str]] = defaultdict(list)

    dedup_counts: Counter[str] = Counter()
    dedup_sources: dict[str, list[str]] = defaultdict(list)

    col_counts: Counter[str] = Counter()
    upstream_set: set[str] = set()

    for snippet in snippets:
        # Fast pre-filter before full AST parsing
        if target_base and target_base not in snippet.sql.lower():
            continue

        statements = parse_sql_statements(snippet.sql, preferred_dialect=snippet.dialect)
        for stmt in statements:
            cte_names = _extract_cte_names(stmt)

            # Collect all physical tables referenced in this statement
            tables_in_stmt = [
                t
                for t in stmt.find_all(exp.Table)
                if t.name and t.name.lower() not in cte_names
            ]

            matching_tables = [
                t for t in tables_in_stmt if tables_match(_full_table_ident(t), target_table)
            ]
            if not matching_tables:
                continue

            analysis.matching_queries += 1
            if snippet.source not in analysis.example_references and len(analysis.example_references) < 12:
                analysis.example_references.append(snippet.source)

            # Build alias -> canonical table name map for this statement (including passthrough CTEs)
            cte_to_fqn = _resolve_passthrough_ctes(stmt, cte_names)
            alias_map: dict[str, str] = {}
            target_aliases: set[str] = set()
            for t in tables_in_stmt:
                fqn = _full_table_ident(t)
                base = table_basename(fqn)
                alias = t.alias.lower() if t.alias else base
                alias_map[alias] = fqn
                alias_map[base] = fqn
                if tables_match(fqn, target_table):
                    target_aliases.add(alias)
                    target_aliases.add(base)

            for t in stmt.find_all(exp.Table):
                if not t.name:
                    continue
                tname_lower = t.name.lower()
                if tname_lower in cte_to_fqn:
                    fqn = cte_to_fqn[tname_lower]
                    alias = t.alias.lower() if t.alias else tname_lower
                    alias_map[alias] = fqn
                    alias_map[tname_lower] = fqn
                    if tables_match(fqn, target_table):
                        target_aliases.add(alias)
                        target_aliases.add(tname_lower)

            single_table_query = len({table_basename(_full_table_ident(t)) for t in tables_in_stmt}) == 1

            # 1. Extract JOIN patterns involving the target table (including via passthrough CTEs)
            for join in stmt.find_all(exp.Join):
                join_tbl = join.this
                if not isinstance(join_tbl, exp.Table):
                    continue
                join_fqn = _full_table_ident(join_tbl)
                join_base = table_basename(join_fqn)
                if join_base in cte_names:
                    if join_base in cte_to_fqn:
                        join_fqn = cte_to_fqn[join_base]
                    else:
                        continue

                on_expr = join.args.get("on")
                using_exprs = join.args.get("using")

                join_kind = " ".join(
                    p for p in (join.side, join.kind, "JOIN") if p
                ).strip().upper()

                if on_expr is not None:
                    on_cols = list(on_expr.find_all(exp.Column))
                    on_tables = {c.table.lower() for c in on_cols if c.table}
                    involves_target = (
                        tables_match(join_fqn, target_table)
                        or bool(on_tables & target_aliases)
                    )
                    if not involves_target:
                        continue

                    # Identify the peer table in the join
                    if tables_match(join_fqn, target_table):
                        peer_candidates = [
                            table_basename(alias_map[a])
                            for a in on_tables
                            if a in alias_map and a not in target_aliases
                        ]
                        peer_table = peer_candidates[0] if peer_candidates else "unknown"
                    else:
                        peer_table = table_basename(join_fqn)

                    cond_sql = _canonicalize_expression(
                        on_expr, alias_map, redact_sensitive=redact_sensitive
                    )
                    key = (peer_table, join_kind, cond_sql)
                    join_counts[key] += 1
                    if snippet.source not in join_sources[key] and len(join_sources[key]) < 5:
                        join_sources[key].append(snippet.source)
                elif using_exprs:
                    cols_str = ", ".join(u.name for u in using_exprs if hasattr(u, "name"))
                    peer_table = (
                        "other"
                        if tables_match(join_fqn, target_table)
                        else table_basename(join_fqn)
                    )
                    key = (peer_table, join_kind, f"USING ({cols_str})")
                    join_counts[key] += 1
                    if snippet.source not in join_sources[key] and len(join_sources[key]) < 5:
                        join_sources[key].append(snippet.source)

            # 2. Extract recurring WHERE filters
            for where in stmt.find_all(exp.Where):
                scope_sel = where.find_ancestor(exp.Select)
                where_single_target = single_table_query
                if not where_single_target and scope_sel is not None:
                    scope_tables = [
                        t
                        for t in scope_sel.find_all(exp.Table)
                        if t.find_ancestor(exp.Select) is scope_sel and t.name
                    ]
                    if len(scope_tables) == 1:
                        st0 = scope_tables[0]
                        st0_name = st0.name.lower()
                        st0_fqn = cte_to_fqn.get(st0_name, _full_table_ident(st0))
                        where_single_target = tables_match(st0_fqn, target_table)

                for pred in _split_and_predicates(where.this):
                    pred_cols = list(pred.find_all(exp.Column))
                    if not pred_cols:
                        continue
                    pred_tables = {c.table.lower() for c in pred_cols if c.table}
                    if where_single_target or not pred_tables or (pred_tables & target_aliases):
                        pred_sql = _canonicalize_expression(
                            pred,
                            alias_map,
                            redact_sensitive=redact_sensitive,
                            default_table=target_base if where_single_target else None,
                        )
                        filter_counts[pred_sql] += 1
                        if snippet.source not in filter_sources[pred_sql] and len(filter_sources[pred_sql]) < 5:
                            filter_sources[pred_sql].append(snippet.source)

            # 3. Extract QUALIFY / ROW_NUMBER / DISTINCT ON deduplication idioms
            for qualify in stmt.find_all(exp.Qualify):
                q_sql = _canonicalize_expression(
                    qualify.this, alias_map, redact_sensitive=redact_sensitive
                )
                label = f"QUALIFY {q_sql}"
                dedup_counts[label] += 1
                if snippet.source not in dedup_sources[label] and len(dedup_sources[label]) < 5:
                    dedup_sources[label].append(snippet.source)

            for window in stmt.find_all(exp.Window):
                if window.find_ancestor(exp.Qualify) is not None:
                    continue
                if isinstance(window.this, (exp.RowNumber, exp.Anonymous)):
                    func_name = window.this.sql().upper()
                    if "ROW_NUMBER" in func_name:
                        w_sql = _canonicalize_expression(
                            window, alias_map, redact_sensitive=redact_sensitive
                        )
                        dedup_counts[w_sql] += 1
                        if snippet.source not in dedup_sources[w_sql] and len(dedup_sources[w_sql]) < 5:
                            dedup_sources[w_sql].append(snippet.source)

            for distinct in stmt.find_all(exp.Distinct):
                on_clause = distinct.args.get("on")
                if on_clause is not None:
                    d_sql = f"DISTINCT ON ({_canonicalize_expression(on_clause, alias_map, redact_sensitive=redact_sensitive)})"
                    dedup_counts[d_sql] += 1
                    if snippet.source not in dedup_sources[d_sql] and len(dedup_sources[d_sql]) < 5:
                        dedup_sources[d_sql].append(snippet.source)

            # 4. Track referenced columns for target table
            seen_cols_in_stmt: set[str] = set()
            for col in stmt.find_all(exp.Column):
                if not col.name or col.name == "*":
                    continue
                col_tbl = col.table.lower() if col.table else ""
                if col_tbl:
                    if col_tbl in target_aliases:
                        seen_cols_in_stmt.add(col.name.lower())
                elif single_table_query:
                    seen_cols_in_stmt.add(col.name.lower())

            for c in seen_cols_in_stmt:
                col_counts[c] += 1

            # 5. If this statement creates/defines the target table, record upstream tables
            if isinstance(stmt, exp.Create) and isinstance(stmt.this, exp.Table):
                created_fqn = _full_table_ident(stmt.this)
                if tables_match(created_fqn, target_table):
                    for t in tables_in_stmt:
                        fqn = _full_table_ident(t)
                        if not tables_match(fqn, target_table):
                            upstream_set.add(fqn)

    analysis.joins = [
        JoinPattern(
            target_table=peer,
            join_type=jtype,
            condition=cond,
            count=cnt,
            sources=join_sources[(peer, jtype, cond)],
        )
        for (peer, jtype, cond), cnt in join_counts.most_common(15)
    ]
    analysis.filters = [
        FilterPattern(
            predicate=pred,
            count=cnt,
            sources=filter_sources[pred],
        )
        for pred, cnt in filter_counts.most_common(15)
    ]
    analysis.dedup_patterns = [
        DeduplicationPattern(
            pattern=pat,
            count=cnt,
            sources=dedup_sources[pat],
        )
        for pat, cnt in dedup_counts.most_common(10)
    ]
    analysis.column_usage = dict(col_counts.most_common())
    analysis.upstream_tables = sorted(upstream_set)
    return analysis
