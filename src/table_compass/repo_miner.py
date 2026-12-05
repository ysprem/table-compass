"""Local repository miner for TableCompass (Layer 1 — zero DB credentials required)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import yaml

from table_compass.models import RepoUsageDigest
from table_compass.sql_analyzer import (
    SqlSnippet,
    analyze_sql_corpus,
    extract_sql_from_file,
    preprocess_dbt_sql,
    table_basename,
    tables_match,
)

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".table-compass",
    "dist",
    "build",
    "dbt_packages",
    "logs",
}

SUPPORTED_EXTENSIONS = {".sql", ".py", ".ipynb", ".lkml"}
MAX_FILE_BYTES = 1_500_000


def mine_repo_usage(table_name: str, repo_path: str | Path = ".") -> RepoUsageDigest:
    """Scan a local codebase for upstream lineage, joins, filters, and column usage."""
    root = Path(repo_path).resolve()
    digest = RepoUsageDigest(table_name=table_name, repo_path=str(root))
    if not root.exists():
        return digest

    target_base = table_basename(table_name)
    snippets: list[SqlSnippet] = []
    definition_files: set[str] = set()
    upstream_tables: set[str] = set()
    downstream_models: set[str] = set()

    # 1. Parse dbt manifest.json if available for exact lineage & docs
    _enrich_from_dbt_manifest(
        root, table_name, digest, definition_files, upstream_tables, downstream_models
    )

    # 2. Walk repository files
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in SKIP_DIRS and not (d == "target" and Path(dirpath, "dbt_project.yml").exists())
        ]
        for fname in filenames:
            fpath = Path(dirpath) / fname
            suffix = fpath.suffix.lower()

            # Check dbt schema.yml / properties YAML files for documentation
            if suffix in {".yml", ".yaml"} and fpath.stat().st_size <= MAX_FILE_BYTES:
                _enrich_from_dbt_yaml(fpath, table_name, digest)
                continue

            if suffix not in SUPPORTED_EXTENSIONS:
                continue

            try:
                if fpath.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue

            digest.files_scanned += 1
            rel_path = str(fpath.relative_to(root))

            # Detect if this SQL file defines the target table (dbt model convention)
            if suffix == ".sql" and fpath.stem.lower() == target_base:
                definition_files.add(rel_path)
                try:
                    raw = fpath.read_text(encoding="utf-8", errors="ignore")
                    _, refs = preprocess_dbt_sql(raw)
                    for r in refs:
                        if not tables_match(r, table_name):
                            upstream_tables.add(r)
                except OSError:
                    pass

            file_snippets = extract_sql_from_file(fpath)
            for snip in file_snippets:
                # Re-anchor source display path relative to repo root
                rel_src = snip.source.replace(str(root) + os.sep, "")
                snippets.append(SqlSnippet(sql=snip.sql, source=rel_src, dialect=snip.dialect))

                # If another dbt model references this table, track it as downstream
                if suffix == ".sql" and fpath.stem.lower() != target_base:
                    if target_base and target_base in snip.sql.lower():
                        downstream_models.add(rel_path)

    # 3. Run AST analysis across all extracted SQL snippets
    analysis = analyze_sql_corpus(snippets, target_table=table_name, redact_sensitive=False)

    digest.matching_queries = analysis.matching_queries
    digest.joins = analysis.joins
    digest.filters = analysis.filters
    digest.dedup_patterns = analysis.dedup_patterns
    digest.column_usage = analysis.column_usage
    digest.example_references = analysis.example_references

    for up in analysis.upstream_tables:
        upstream_tables.add(up)

    digest.definition_files = sorted(definition_files)
    digest.upstream_tables = sorted(upstream_tables)
    digest.downstream_models = sorted(downstream_models)[:20]
    return digest


def _enrich_from_dbt_manifest(
    root: Path,
    table_name: str,
    digest: RepoUsageDigest,
    definition_files: set[str],
    upstream_tables: set[str],
    downstream_models: set[str],
) -> None:
    manifest_candidates = [
        root / "target" / "manifest.json",
        *root.glob("*/target/manifest.json"),
    ]
    for mpath in manifest_candidates:
        if not mpath.is_file():
            continue
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        nodes = data.get("nodes", {})
        sources = data.get("sources", {})
        all_entities = {**nodes, **sources}

        matched_unique_ids: set[str] = set()
        for uid, node in all_entities.items():
            node_name = node.get("alias") or node.get("name") or ""
            rel_name = node.get("relation_name") or node_name
            if tables_match(rel_name, table_name) or tables_match(node_name, table_name):
                matched_unique_ids.add(uid)
                if node.get("original_file_path"):
                    definition_files.add(node["original_file_path"])
                if node.get("description") and not digest.dbt_description:
                    digest.dbt_description = str(node["description"]).strip()
                for col_name, col_meta in (node.get("columns") or {}).items():
                    desc = (col_meta or {}).get("description")
                    if desc:
                        digest.dbt_column_descriptions[col_name.lower()] = str(desc).strip()
                for dep_id in (node.get("depends_on") or {}).get("nodes", []):
                    dep = all_entities.get(dep_id)
                    if dep:
                        upstream_tables.add(dep.get("name") or dep_id)

        if matched_unique_ids:
            for uid, node in nodes.items():
                deps = set((node.get("depends_on") or {}).get("nodes", []))
                if deps & matched_unique_ids:
                    downstream_models.add(node.get("original_file_path") or node.get("name") or uid)


def _enrich_from_dbt_yaml(yaml_path: Path, table_name: str, digest: RepoUsageDigest) -> None:
    try:
        content = yaml.safe_load(yaml_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return
    if not isinstance(content, dict):
        return

    # Check dbt `models:` list
    for model in content.get("models") or []:
        if not isinstance(model, dict):
            continue
        mname = str(model.get("name", ""))
        if mname and tables_match(mname, table_name):
            if model.get("description") and not digest.dbt_description:
                digest.dbt_description = str(model["description"]).strip()
            for col in model.get("columns") or []:
                if isinstance(col, dict) and col.get("name") and col.get("description"):
                    digest.dbt_column_descriptions[str(col["name"]).lower()] = str(
                        col["description"]
                    ).strip()

    # Check dbt `sources:` -> `tables:` list
    for src in content.get("sources") or []:
        if not isinstance(src, dict):
            continue
        src_name = str(src.get("name", ""))
        for tbl in src.get("tables") or []:
            if not isinstance(tbl, dict):
                continue
            tname = str(tbl.get("name", ""))
            fqn = f"{src_name}.{tname}" if src_name else tname
            if tname and (tables_match(fqn, table_name) or tables_match(tname, table_name)):
                if tbl.get("description") and not digest.dbt_description:
                    digest.dbt_description = str(tbl["description"]).strip()
                for col in tbl.get("columns") or []:
                    if isinstance(col, dict) and col.get("name") and col.get("description"):
                        digest.dbt_column_descriptions[str(col["name"]).lower()] = str(
                            col["description"]
                        ).strip()
