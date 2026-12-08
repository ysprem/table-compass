---
name: table-compass
description: >-
  Research an unfamiliar SQL table or dataset BEFORE writing analytical SQL.
  Use whenever the user asks to query, join, debug, or analyze a table you have
  not verified in this session—or when asked to document or onboard a dataset.
  Mines the local codebase (dbt, SQL, Python, notebooks, LookML), live warehouse
  metadata, and optional query history to synthesize and cache a 1-page Table
  Dossier in `.table-compass/tables/`.
---

# TableCompass: Pre-SQL Table Research Playbook

Never write analytical SQL against an unfamiliar table from column names alone.
First establish **grain, cost/partition guardrails, canonical joins, standard filters, and trap columns** using the 4-step workflow below.

## Step 1: Check the Cached Table Dossier First

Call `check_dossier(table_fqn, repo_path)` (or inspect `.table-compass/tables/`).

- If status is **`fresh`** (exists and live `schema_hash` matches, or no live connection is configured and the dossier is recent): read the cached dossier and jump straight to Step 4.
- If status is **`stale`** or **`missing`**: proceed to Step 2.

## Step 2: Gather Signals (Graceful Degradation)

Run the available signal gatherers in order—skip any layer that is unavailable or permission-blocked without failing the task:

1. **Local Repo Mining (Always run — zero DB credentials required):**
   Call `mine_repo_usage(table_name, repo_path)` to extract upstream dbt/SQL lineage, top `JOIN` predicates, recurring `WHERE` filters (e.g., excluding internal/test rows or cancelled orders), deduplication patterns (`QUALIFY`, `ROW_NUMBER`, `DISTINCT ON`), and column usage frequencies across `.sql`, dbt models/`manifest.json`, `.py`, `.ipynb`, and `.lkml`.
2. **Live Warehouse Metadata (Read-only, cost-capped):**
   - If the user's warehouse is supported (`duckdb`, `postgres`, `bigquery`, `snowflake`), call `inspect_table(table_fqn, dialect, connection)`.
   - **BYO-MCP / BYO-CLI fallback:** If the user works on another engine (ClickHouse, Databricks, Trino, Redshift, etc.) or already has a warehouse MCP/CLI authenticated (`bq`, `snow`, `psql`, `dbt`), use their existing tool to fetch:
     - Schema & column comments
     - Partitioning, clustering/sort keys, row count / byte size
     - A cost-safe 5-row sample (prefer `bq head` / `TABLESAMPLE` / partition-filtered `LIMIT 5`; never run `SELECT *` without a limit on an unpartitioned warehouse table)
3. **Warehouse Query History (Optional):**
   Call `mine_query_history(table_fqn, dialect, connection, days=30)`.
   - The server parses historical SQL **locally** via `sqlglot` and returns only a compact statistical digest (top joins, filters, active vs. unused columns).
   - If permission-denied or unsupported, rely cleanly on Step 2.1 (repo usage).

## Step 3: Synthesize & Cache the 1-Page Table Dossier

Read `references/dossier-template.md` and synthesize a concise, high-signal dossier. Pay special attention to **silent-error traps**:
- **Grain & fan-out traps:** Does one business entity (e.g., `order_id`) span multiple rows (e.g., line items)? Warn explicitly if summing an order-level column across line-item rows would double-count.
- **Standard filters:** Highlight `WHERE` predicates appearing in >50% of repo or historical queries (test accounts, bots, cancelled/deleted rows).
- **Trap / deprecated columns:** Flag columns present in schema that are rarely/never used in recent queries, or have high null rates, when a newer canonical column exists.
- **Cost & partition guardrails:** State mandatory partition filters and cluster/sort key ordering.

Call `save_dossier(table_fqn, markdown_body, metadata)` to write `.table-compass/tables/<safe_fqn>.md`. Any existing `<!-- human-notes:start --> ... <!-- human-notes:end -->` section is automatically preserved across refreshes.

## Step 4: Lint & Write Verified SQL

Before executing or returning final analytical SQL:
- Call `lint_sql(sql, repo_path, dialect)` to statically verify your query against cached Table Dossiers and AST guardrails (catches accidental write/DDL statements, unbounded `SELECT *`, missing partition filters, missing tribal `WHERE` exclusions, deprecated/high-null columns, grain fan-out aggregations, and non-canonical join keys).
- Resolve any errors or unintended warnings—and explicitly note any default tribal filters applied in your answer.
- Respect the verified table grain when aggregating or joining.
- If a `dry_run` check is available on a cloud warehouse, validate syntax and scan cost before executing expensive queries.
