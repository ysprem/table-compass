"""Git-friendly Table Dossier cache manager (.table-compass/tables/<fqn>.md)."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from table_compass.models import (
    DeduplicationPattern,
    DossierStatus,
    FilterPattern,
    HistoryDigest,
    JoinPattern,
    RepoUsageDigest,
    TableGuardrails,
    TableMetadata,
)
from table_compass.sql_analyzer import normalize_table_name, table_basename, tables_match

DOSSIER_DIR = ".table-compass/tables"
HUMAN_NOTES_START = "<!-- human-notes:start -->"
HUMAN_NOTES_END = "<!-- human-notes:end -->"
DEFAULT_HUMAN_NOTES = (
    f"{HUMAN_NOTES_START}\n"
    "## Human Notes\n"
    "_Add team-specific caveats, backfill notes, or owner contacts here. "
    "Preserved automatically when TableCompass refreshes this dossier._\n"
    f"{HUMAN_NOTES_END}"
)

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_HUMAN_NOTES_RE = re.compile(
    re.escape(HUMAN_NOTES_START) + r".*?" + re.escape(HUMAN_NOTES_END),
    re.DOTALL,
)


def dossier_path_for(table_fqn: str, repo_path: str | Path = ".") -> Path:
    """Resolve the canonical cache file path for a table FQN inside a repo."""
    norm = normalize_table_name(table_fqn)
    safe = re.sub(r"[^a-z0-9._-]+", "_", norm).strip("._") or "table"
    return Path(repo_path).resolve() / DOSSIER_DIR / f"{safe}.md"


def resolve_dossier_path(table_fqn: str, repo_path: str | Path = ".") -> Path | None:
    """Find an existing cached dossier matching exact FQN or table basename."""
    exact = dossier_path_for(table_fqn, repo_path=repo_path)
    if exact.is_file():
        return exact

    cache_dir = Path(repo_path).resolve() / DOSSIER_DIR
    if not cache_dir.is_dir():
        return None

    for candidate in sorted(cache_dir.glob("*.md")):
        if tables_match(candidate.stem, table_fqn):
            return candidate
        try:
            meta = parse_frontmatter(candidate.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        fm_table = str(meta.get("table", "")).strip()
        if fm_table and tables_match(fm_table, table_fqn):
            return candidate
    return None


def parse_frontmatter(markdown: str) -> dict[str, Any]:
    """Extract YAML frontmatter from a dossier file."""
    match = _FRONTMATTER_RE.match(markdown)
    if not match:
        return {}
    try:
        parsed = yaml.safe_load(match.group(1))
        return parsed if isinstance(parsed, dict) else {}
    except yaml.YAMLError:
        return {}


def check_dossier(
    table_fqn: str,
    repo_path: str | Path = ".",
    live_schema_hash: str | None = None,
) -> DossierStatus:
    """Check whether a cached dossier exists and whether its schema hash is still fresh."""
    resolved = resolve_dossier_path(table_fqn, repo_path=repo_path)
    path = resolved or dossier_path_for(table_fqn, repo_path=repo_path)
    if resolved is None:
        return DossierStatus(
            table_fqn=table_fqn,
            status="missing",
            dossier_path=str(path),
            live_schema_hash=live_schema_hash,
            reason="No cached dossier found.",
        )

    content = path.read_text(encoding="utf-8")
    meta = parse_frontmatter(content)
    cached_hash = str(meta.get("schema_hash", "")) or None
    researched_at = str(meta.get("researched_at", "")) or None

    if live_schema_hash and cached_hash and live_schema_hash != cached_hash:
        return DossierStatus(
            table_fqn=table_fqn,
            status="stale",
            dossier_path=str(path),
            researched_at=researched_at,
            cached_schema_hash=cached_hash,
            live_schema_hash=live_schema_hash,
            reason=f"Schema drifted: cached hash {cached_hash} != live hash {live_schema_hash}.",
            content=content,
        )

    return DossierStatus(
        table_fqn=table_fqn,
        status="fresh",
        dossier_path=str(path),
        researched_at=researched_at,
        cached_schema_hash=cached_hash,
        live_schema_hash=live_schema_hash,
        content=content,
    )


def save_dossier(
    table_fqn: str,
    markdown_body: str,
    repo_path: str | Path = ".",
    dialect: str = "unknown",
    schema_hash: str | None = None,
    sources_used: list[str] | None = None,
) -> Path:
    """Write a Table Dossier to .table-compass/tables/, preserving existing Human Notes."""
    path = dossier_path_for(table_fqn, repo_path=repo_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    existing_human_notes: str | None = None
    if path.is_file():
        old_text = path.read_text(encoding="utf-8")
        match = _HUMAN_NOTES_RE.search(old_text)
        if match:
            existing_human_notes = match.group(0)

    # Strip any duplicate frontmatter passed in markdown_body
    body = _FRONTMATTER_RE.sub("", markdown_body).strip()

    # Preserve human notes block if one already existed on disk
    if existing_human_notes:
        if _HUMAN_NOTES_RE.search(body):
            body = _HUMAN_NOTES_RE.sub(existing_human_notes, body)
        else:
            body = f"{body}\n\n{existing_human_notes}"
    elif HUMAN_NOTES_START not in body:
        body = f"{body}\n\n{DEFAULT_HUMAN_NOTES}"

    frontmatter_dict: dict[str, Any] = {
        "table": table_fqn,
        "dialect": dialect,
        "schema_hash": schema_hash or "",
        "researched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources_used": sources_used or [],
    }
    fm_yaml = yaml.safe_dump(frontmatter_dict, sort_keys=False).strip()
    full_doc = f"---\n{fm_yaml}\n---\n\n{body}\n"
    path.write_text(full_doc, encoding="utf-8")
    return path


def render_dossier(
    table_fqn: str,
    repo_digest: RepoUsageDigest | None = None,
    table_meta: TableMetadata | None = None,
    history_digest: HistoryDigest | None = None,
) -> str:
    """Deterministically synthesize a crisp 1-page Markdown dossier from gathered signals."""
    lines: list[str] = [f"# `{table_fqn}`", ""]

    description = (
        (table_meta.storage.description if table_meta else None)
        or (repo_digest.dbt_description if repo_digest else None)
    )
    if description:
        lines.extend([f"> {description}", ""])

    # 1. Cost & Storage Guardrails
    lines.append("## Storage, Grain & Cost Guardrails")
    if table_meta:
        s = table_meta.storage
        size_str = _format_bytes(s.size_bytes) if s.size_bytes is not None else "unknown size"
        row_str = f"{s.row_count:,} rows" if s.row_count is not None else "unknown rows"
        lines.append(f"- **Size:** {row_str} ({size_str}), type `{s.table_type or 'TABLE'}`")
        if s.partition_columns:
            lines.append(
                f"- **Partition filter (mandatory on large tables):** `{', '.join(s.partition_columns)}`"
            )
        if s.cluster_columns:
            lines.append(f"- **Cluster / sort keys:** `{', '.join(s.cluster_columns)}`")
        if s.last_modified:
            lines.append(f"- **Last modified:** {s.last_modified}")
    else:
        lines.append("- _Live warehouse metadata not inspected (repo-only mode)._")

    # Surface deduplication / grain hints automatically
    dedups = list(repo_digest.dedup_patterns if repo_digest else [])
    if history_digest and history_digest.status == "ok":
        dedups.extend(history_digest.dedup_patterns)
    if dedups:
        lines.append("- **Deduplication / grain idioms seen in queries:**")
        for d in dedups[:5]:
            lines.append(f"  - `{d.pattern}` _(seen {d.count}×)_")
    lines.append("")

    # 2. Canonical Joins
    joins = list(repo_digest.joins if repo_digest else [])
    if history_digest and history_digest.status == "ok":
        joins.extend(history_digest.joins)
    lines.append("## Canonical Joins")
    if joins:
        for j in joins[:8]:
            src_note = f" — e.g. `{j.sources[0]}`" if j.sources else ""
            lines.append(
                f"- `{j.join_type} {j.target_table} ON {j.condition}` _(seen {j.count}×{src_note})_"
            )
    else:
        lines.append("- _No join patterns observed yet._")
    lines.append("")

    # 3. Standard Filters
    filters = list(repo_digest.filters if repo_digest else [])
    total_q = (repo_digest.matching_queries if repo_digest else 0) + (
        history_digest.queries_analyzed if history_digest and history_digest.status == "ok" else 0
    )
    if history_digest and history_digest.status == "ok":
        filters.extend(history_digest.filters)
    lines.append("## Standard Filters (Tribal Rules)")
    if filters:
        for f in filters[:10]:
            freq = f"{f.count}/{total_q}" if total_q else f"{f.count}×"
            lines.append(f"- `{f.predicate}` _(seen in {freq} queries)_")
    else:
        lines.append("- _No recurring WHERE filters observed._")
    lines.append("")

    # 4. Column Notes & Unused / Trap Column Flags
    col_usage: dict[str, int] = {}
    if repo_digest:
        for k, v in repo_digest.column_usage.items():
            col_usage[k.lower()] = col_usage.get(k.lower(), 0) + v
    if history_digest and history_digest.status == "ok":
        for k, v in history_digest.column_usage.items():
            col_usage[k.lower()] = col_usage.get(k.lower(), 0) + v

    dbt_col_docs = repo_digest.dbt_column_descriptions if repo_digest else {}
    null_filter_cols = extract_null_filter_columns(filters)

    lines.append("## Columns & Potential Traps")
    if table_meta and table_meta.columns:
        lines.append("| Column | Type | Null % | Unique | Query Refs | Notes |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :--- |")
        for c in table_meta.columns:
            cname = c.name.lower()
            refs = col_usage.get(cname, 0)
            null_s = f"{c.null_pct:.1f}%" if c.null_pct is not None else "—"
            uniq_s = f"{c.approx_unique:,}" if c.approx_unique is not None else "—"
            note_parts: list[str] = []
            doc = c.description or dbt_col_docs.get(cname)
            if doc:
                note_parts.append(doc)
            if total_q >= 2 and refs == 0:
                note_parts.append("Unused in observed queries — verify before using")
            if c.null_pct is not None and c.null_pct >= 50.0:
                if cname in null_filter_cols:
                    note_parts.append("Active IS NULL filter column (sparse by design)")
                else:
                    note_parts.append(f"High nulls ({c.null_pct:.0f}%)")
            notes = "; ".join(note_parts) if note_parts else "—"
            lines.append(f"| `{c.name}` | `{c.data_type}` | {null_s} | {uniq_s} | {refs} | {notes} |")
    elif col_usage:
        lines.append("Columns observed in repo/history queries:")
        for cname, cnt in list(col_usage.items())[:25]:
            doc = f" — {dbt_col_docs[cname]}" if cname in dbt_col_docs else ""
            lines.append(f"- `{cname}` _(referenced {cnt}×)_{doc}")
    else:
        lines.append("- _No column metadata available._")
    lines.append("")

    # 5. Upstream Lineage & References
    lines.append("## Upstream Lineage & Repo References")
    if repo_digest:
        if repo_digest.definition_files:
            lines.append(
                "- **Defined in:** " + ", ".join(f"`{p}`" for p in repo_digest.definition_files)
            )
        if repo_digest.upstream_tables:
            lines.append(
                "- **Upstream tables:** " + ", ".join(f"`{t}`" for t in repo_digest.upstream_tables)
            )
        if repo_digest.downstream_models:
            lines.append(
                "- **Downstream models:** "
                + ", ".join(f"`{m}`" for m in repo_digest.downstream_models[:8])
            )
        if repo_digest.example_references:
            lines.append(
                "- **Example queries:** "
                + ", ".join(f"`{r}`" for r in repo_digest.example_references[:8])
            )
    else:
        lines.append("- _Repo scan not run._")

    lines.extend(["", DEFAULT_HUMAN_NOTES])
    return "\n".join(lines)


def _format_bytes(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


_PARTITION_BY_RE = re.compile(
    r"\bPARTITION\s+BY\s+([^)\n]+?)(?=\s+ORDER\s+BY\b|\s*\))",
    re.IGNORECASE,
)
_DISTINCT_ON_RE = re.compile(r"\bDISTINCT\s+ON\s*\(([^)\n]+)\)", re.IGNORECASE)
_DO_NOT_SUM_RE = re.compile(
    r"(?:do\s+not|don't|never)\s+(?:sum|avg|average|aggregate)\s+`?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)`?",
    re.IGNORECASE,
)
_PARTITION_LINE_RE = re.compile(
    r"\*\*Partition[^*]*:\*\*\s*`([^`]+)`",
    re.IGNORECASE,
)
_FILTER_BULLET_RE = re.compile(
    r"^-\s+`([^`]+)`\s+_\(seen(?:\s+in)?\s+(\d+)(?:/(\d+))?",
    re.IGNORECASE,
)
_JOIN_BULLET_RE = re.compile(
    r"^-\s+`((?:(?:LEFT|RIGHT|FULL|INNER|CROSS|OUTER)\s+)*JOIN)\s+([^\s`]+)\s+ON\s+([^`]+)`\s+_\(seen\s+(\d+)",
    re.IGNORECASE,
)
_DEDUP_BULLET_RE = re.compile(
    r"^\s*-\s+`([^`]+)`\s+_\(seen\s+(\d+)",
    re.IGNORECASE,
)
_TRAP_NOTE_KEYWORDS = (
    "unused in observed",
    "high nulls",
    "deprecated",
    "do not use",
    "don't use",
    "legacy",
    "obsolete",
)
_NON_ADDITIVE_NOTE_KEYWORDS = (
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


_IS_NULL_FILTER_RE = re.compile(
    r"(?:^|[\s(])`?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)`?\s+IS\s+(?:NOT\s+)?NULL\b",
    re.IGNORECASE,
)
_HARD_TRAP_KEYWORDS = (
    "unused in observed",
    "deprecated",
    "do not use",
    "don't use",
    "legacy",
    "obsolete",
)


def extract_null_filter_columns(filters: list[FilterPattern]) -> set[str]:
    """Return normalized column names actively used in IS [NOT] NULL tribal filters (e.g. deleted_at)."""
    cols: set[str] = set()
    for fp in filters:
        for match in _IS_NULL_FILTER_RE.finditer(fp.predicate):
            col = table_basename(match.group(1))
            if col:
                cols.add(col)
    return cols


def extract_dedup_partition_keys(pattern: str) -> list[str]:
    """Extract normalized column names used in PARTITION BY or DISTINCT ON dedup idioms."""
    keys: list[str] = []
    for regex in (_PARTITION_BY_RE, _DISTINCT_ON_RE):
        for match in regex.finditer(pattern):
            for raw_expr in match.group(1).split(","):
                col = raw_expr.strip().strip("`\"'[]")
                if not col:
                    continue
                # Strip table qualifier (e.g. order_line_items.order_id -> order_id)
                base = table_basename(col)
                if base and base not in keys:
                    keys.append(base)
    return keys


def extract_non_additive_hints(text: str) -> dict[str, str]:
    """Detect explicit 'do not sum <col>' / 'never aggregate <col>' warnings in docs or notes."""
    hints: dict[str, str] = {}
    if not text:
        return hints
    for match in _DO_NOT_SUM_RE.finditer(text):
        col = table_basename(match.group(1))
        if col:
            hints[col] = f"Documentation warns: '{match.group(0).strip()}'"
    return hints


def parse_dossier_guardrails(
    markdown: str,
    table_fqn: str,
    source: str = "dossier",
) -> TableGuardrails:
    """Parse structured pre-SQL guardrails from a TableCompass Markdown dossier."""
    guardrails = TableGuardrails(table_fqn=table_fqn, source=source)
    fm = parse_frontmatter(markdown)
    body = _FRONTMATTER_RE.sub("", markdown)

    # 1. Optional explicit YAML frontmatter overrides
    for pcol in fm.get("partition_columns") or []:
        c = table_basename(str(pcol))
        if c and c not in guardrails.partition_columns:
            guardrails.partition_columns.append(c)

    for dkey in fm.get("dedup_partition_keys") or []:
        c = table_basename(str(dkey))
        if c and c not in guardrails.dedup_partition_keys:
            guardrails.dedup_partition_keys.append(c)

    for raw_filter in fm.get("required_filters") or []:
        if isinstance(raw_filter, str) and raw_filter.strip():
            guardrails.required_filters.append(
                FilterPattern(predicate=raw_filter.strip(), count=999, sources=[source])
            )

    pinned_traps: set[str] = set()
    fm_traps = fm.get("trap_columns")
    if isinstance(fm_traps, dict):
        for col, reason in fm_traps.items():
            cname = table_basename(str(col))
            guardrails.trap_columns[cname] = str(reason)
            pinned_traps.add(cname)
    elif isinstance(fm_traps, list):
        for col in fm_traps:
            cname = table_basename(str(col))
            guardrails.trap_columns[cname] = "Flagged as trap column in dossier frontmatter"
            pinned_traps.add(cname)

    fm_non_add = fm.get("non_additive_columns")
    if isinstance(fm_non_add, dict):
        for col, reason in fm_non_add.items():
            guardrails.non_additive_columns[table_basename(str(col))] = str(reason)
    elif isinstance(fm_non_add, list):
        for col in fm_non_add:
            guardrails.non_additive_columns[table_basename(str(col))] = (
                "Flagged as non-additive across table grain in dossier frontmatter"
            )

    # 2. Extract global 'do not sum <col>' hints from descriptions & human notes
    for col, reason in extract_non_additive_hints(body).items():
        guardrails.non_additive_columns.setdefault(col, reason)

    # 3. Walk Markdown sections
    section = ""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            section = stripped[3:].strip().lower()
            continue

        # Partition columns line
        pmatch = _PARTITION_LINE_RE.search(stripped)
        if pmatch:
            for raw_col in pmatch.group(1).split(","):
                c = table_basename(raw_col)
                if c and c not in guardrails.partition_columns:
                    guardrails.partition_columns.append(c)
            continue

        if "storage" in section or "grain" in section or "cost" in section:
            dmatch = _DEDUP_BULLET_RE.match(line)
            if dmatch:
                pat = dmatch.group(1).strip()
                cnt = int(dmatch.group(2))
                upper = pat.upper()
                if any(tok in upper for tok in ("QUALIFY", "ROW_NUMBER", "DISTINCT ON", "PARTITION BY")):
                    guardrails.dedup_patterns.append(
                        DeduplicationPattern(pattern=pat, count=cnt, sources=[source])
                    )
                    for key in extract_dedup_partition_keys(pat):
                        if key not in guardrails.dedup_partition_keys:
                            guardrails.dedup_partition_keys.append(key)

        elif "join" in section:
            jmatch = _JOIN_BULLET_RE.match(stripped)
            if jmatch:
                guardrails.canonical_joins.append(
                    JoinPattern(
                        join_type=jmatch.group(1).strip().upper(),
                        target_table=jmatch.group(2).strip(),
                        condition=jmatch.group(3).strip(),
                        count=int(jmatch.group(4)),
                        sources=[source],
                    )
                )

        elif "filter" in section:
            fmatch = _FILTER_BULLET_RE.match(stripped)
            if fmatch:
                pred = fmatch.group(1).strip()
                cnt = int(fmatch.group(2))
                total = int(fmatch.group(3)) if fmatch.group(3) else 0
                if total > guardrails.total_queries:
                    guardrails.total_queries = total
                guardrails.required_filters.append(
                    FilterPattern(predicate=pred, count=cnt, sources=[source])
                )

        elif "column" in section or "trap" in section:
            # Markdown table row: | `col` | `type` | 87.5% | 1 | 0 | notes |
            if stripped.startswith("|") and stripped.endswith("|"):
                cells = [c.strip() for c in stripped.strip("|").split("|")]
                if len(cells) >= 6 and cells[0] and not cells[0].startswith(":---") and cells[0].lower() != "column":
                    col_name = table_basename(cells[0].strip("` "))
                    if not col_name:
                        continue
                    guardrails.all_known_columns.add(col_name)
                    null_str = cells[2].rstrip("%").strip()
                    refs_str = cells[4].strip()
                    notes = cells[5].strip()
                    notes_lower = notes.lower()

                    reasons: list[str] = []
                    if any(kw in notes_lower for kw in _TRAP_NOTE_KEYWORDS):
                        reasons.append(notes)
                    else:
                        try:
                            if null_str not in {"—", "-", ""} and float(null_str) >= 50.0:
                                reasons.append(f"High nulls ({null_str}%)")
                        except ValueError:
                            pass
                        try:
                            if (
                                guardrails.total_queries >= 2
                                and refs_str.isdigit()
                                and int(refs_str) == 0
                            ):
                                reasons.append("Unused in observed queries")
                        except ValueError:
                            pass

                    if reasons:
                        guardrails.trap_columns[col_name] = "; ".join(reasons)

                    if any(kw in notes_lower for kw in _NON_ADDITIVE_NOTE_KEYWORDS):
                        guardrails.non_additive_columns[col_name] = notes

    # Exempt columns actively used in IS [NOT] NULL tribal filters (e.g. deleted_at IS NULL)
    # when their only warning is high null rate (sparse by design, not deprecated/unused).
    null_filter_cols = extract_null_filter_columns(guardrails.required_filters)
    for col_name in list(guardrails.trap_columns):
        if col_name in null_filter_cols and col_name not in pinned_traps:
            reason_lower = guardrails.trap_columns[col_name].lower()
            if not any(kw in reason_lower for kw in _HARD_TRAP_KEYWORDS):
                del guardrails.trap_columns[col_name]

    return guardrails
