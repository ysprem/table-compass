# TableCompass

**Zero-infrastructure pre-SQL table research plugin & MCP server for Antigravity, Claude Code, and Codex.**

AI coding agents rarely fail on SQL syntax anymore—they fail on **table context**: wrong row grain (silently double-counting revenue), missing tribal filters (`is_internal_test = FALSE`), fan-out joins, or querying deprecated columns.

Enterprise catalogs (DataHub, OpenMetadata) and ontology servers (NVIDIA Auto Ontology) solve this with Docker Compose stacks, Postgres + `pgvector`, and background ingestion pipelines. **TableCompass is the `ripgrep`-style, zero-infra alternative**: install one plugin, point your agent at an unfamiliar table, and get a verified, git-cached **1-page Table Dossier** in seconds—no Docker, no backend server, no separate LLM API key.

---

## How It Works (4-Layer Graceful Degradation)

Every layer is optional and degrades cleanly if unavailable or permission-blocked:

1. **Local Code & Git Mining (`mine_repo_usage`)** — *Zero DB credentials needed.*
   Parses `.sql`, dbt models & `target/manifest.json` / `schema.yml`, `.py`, `.ipynb`, and `.lkml` locally using [`sqlglot`](https://github.com/tobymao/sqlglot) (30+ SQL dialects) to extract upstream lineage, canonical `JOIN` keys, recurring `WHERE` filters, `QUALIFY`/`ROW_NUMBER` deduplication idioms, and active vs. unused columns.
2. **Read-Only Warehouse Inspection (`inspect_table`)** — *Cost-capped.*
   Thin read-only adapters for **DuckDB / local Parquet & CSV**, **PostgreSQL** (zero-scan `pg_stats`), **BigQuery** (\$0 Tabledata `list_rows` previews + `dry_run`), and **Snowflake**—plus **BYO-MCP / BYO-CLI fallback** for ClickHouse, Databricks, Trino, and Redshift.
3. **Optional Query History Digest (`mine_query_history`)** — *Local aggregation, PII-redacted.*
   Fetches bounded recent queries (`INFORMATION_SCHEMA.JOBS`, `ACCOUNT_USAGE.QUERY_HISTORY`, `pg_stat_statements`), parses them **locally** with `sqlglot`, strips sensitive literals, and returns only a compact statistical digest (never flooding the LLM context with raw SQL).
4. **Git-Committed Dossier Cache (`.table-compass/tables/<fqn>.md`)** — *Drift-checked.*
   Caches the 1-page dossier with a `schema_hash` so future turns and teammates skip re-researching the table. Automatically preserves team-edited `<!-- human-notes:start -->` sections on refresh.

---

## Install (Antigravity, Claude Code, Codex)

One repository packages manifests for all three ecosystems:

### Antigravity
```bash
agy plugin install ./table-compass
# or validate locally before publishing to the Antigravity Marketplace:
agy plugin validate --strict ./table-compass
```

### Claude Code
```text
/plugin marketplace add ysprem/table-compass
/plugin install table-compass@table-compass
```

### Codex CLI / Open Agent Plugins Spec
Point Codex at the repo (uses root `plugin.json`, `skills/table-compass/SKILL.md`, and `mcp.json`), or register the MCP server directly:
```bash
uvx --from git+https://github.com/ysprem/table-compass.git table-compass mcp
```

### Optional Warehouse Extras
DuckDB / Parquet / CSV works out of the box. Add cloud/relational drivers only as needed:
```bash
pip install "table-compass[postgres]"
pip install "table-compass[bigquery]"
pip install "table-compass[snowflake]"
```

---

## 30-Second Local Demo (No Cloud Account Required)

The repo ships a realistic e-commerce warehouse (`examples/demo_ecommerce/`) with **3 classic analytical traps**:
- **Grain trap:** `order_line_items` has 1 row per `(order_id, line_item_id)`, while `order_total_usd` repeats across every line item.
- **Tribal filter trap:** `is_internal_test = TRUE` and `order_status = 'cancelled'` rows silently inflate revenue.
- **Deprecated column trap:** `legacy_gross_revenue` is 87.5% NULL and unused in repo queries (analysts use `net_item_revenue_usd`).

```bash
# 1. Build the local DuckDB warehouse
uv run python examples/demo_ecommerce/build_demo_db.py

# 2. Run TableCompass research end-to-end
uv run table-compass research order_line_items \
  --repo examples/demo_ecommerce \
  --dialect duckdb \
  --connection examples/demo_ecommerce/warehouse.duckdb
# 3. Lint a candidate SQL query against the dossier & repo guardrails
uv run table-compass lint \
  "SELECT SUM(order_total_usd), SUM(legacy_gross_revenue) FROM order_line_items" \
  --repo examples/demo_ecommerce \
  --dialect duckdb \
  --connection examples/demo_ecommerce/warehouse.duckdb
```

TableCompass immediately surfaces:
- Upstream lineage (`raw.shopify_orders`, `raw.shopify_line_items`)
- Canonical join (`JOIN dim_users ON order_line_items.user_id = dim_users.user_id`)
- Tribal filters (`order_line_items.is_internal_test = FALSE` and `order_line_items.order_status = 'completed'` in 4/4 queries)
- Deduplication idiom (`QUALIFY ROW_NUMBER() OVER (PARTITION BY order_line_items.order_id ORDER BY order_line_items.line_item_id) = 1`)
- Trap warning on `legacy_gross_revenue` (**87.5% NULL, 0 query refs — unused in observed queries**)
- Pre-SQL lint findings catching missing tribal filters, `SUM(order_total_usd)` grain fan-out, and `legacy_gross_revenue` before execution

---

## MCP Tools Exposed

| Tool | Purpose |
| :--- | :--- |
| `check_dossier` | Checks `.table-compass/tables/<fqn>.md` for `fresh`, `stale` (schema drift), or `missing`. |
| `mine_repo_usage` | Mines local SQL/dbt/Python/notebooks/LookML via `sqlglot` (no DB credentials needed). |
| `inspect_table` | Read-only schema, storage/partition metadata, column profile, and safe 5-row preview. |
| `mine_query_history` | Optional bounded warehouse query-log digest parsed locally with PII literal redaction. |
| `save_dossier` | Writes `.table-compass/tables/<fqn>.md` while preserving `Human Notes`. |
| `dry_run_sql` | Validates SQL and estimates scan cost / query plan without executing. |
| `lint_sql` | Statically lints candidate SQL against cached dossiers & AST guardrails (read-only firewall, partition & tribal filters, grain fan-out, deprecated columns, join keys). |
| `research_table` | All-in-one pass combining repo mining + optional warehouse/history + dossier rendering. |

---

## Blind A/B First-Try SQL Accuracy Benchmark

We evaluated two fresh same-model agents with zero prior context on **8 natural stakeholder questions** over a 6-table messy DuckDB analytics warehouse (~5,700 rows) + 10-file dbt/SQL/Python repo (`examples/benchmark/`), with no execution retries:

| Arm | Exact First-Try Accuracy | SQL Syntax Errors | Strict `lint_sql` Pass |
| :--- | :---: | :---: | :---: |
| **Control (Schema-Only Baseline)** | **2 / 8 (25.0%)** | 0 | 2 / 8 |
| **Treatment (TableCompass)** | **7 / 8 (87.5%)** | 0 | **8 / 8** |

Every Control failure ran cleanly with **0 syntax errors**, silently returning wrong numbers (up to **+4.0%** off) by missing recurring tribal filters like `dim_customers.deleted_at IS NULL`. Reproduce locally with:

```bash
uv run python examples/benchmark/run_ab_benchmark.py
```

See [examples/benchmark/README.md](examples/benchmark/README.md) for the full methodology, verbatim SQL submissions, and instructions for benchmarking your own agent.

---

## Development

```bash
uv venv && uv pip install -e ".[dev]"
uv run pytest
```

## License

Apache 2.0 — see [LICENSE](LICENSE).
