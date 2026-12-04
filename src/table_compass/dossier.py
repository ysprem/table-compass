"""Git-friendly Table Dossier cache manager (.table-compass/tables/<fqn>.md)."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from table_compass.models import (
    DossierStatus,
    HistoryDigest,
    RepoUsageDigest,
    TableMetadata,
)
from table_compass.sql_analyzer import normalize_table_name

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
    path = dossier_path_for(table_fqn, repo_path=repo_path)
    if not path.is_file():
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
