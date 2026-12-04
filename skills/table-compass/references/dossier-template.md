# Table Dossier Template

Keep dossiers concise (~40–80 lines) so they load cheaply into future agent sessions and stay easy for humans to review in Git PRs.

```markdown
---
table: "<fully_qualified_name>"
dialect: "<duckdb|postgres|bigquery|snowflake|other>"
schema_hash: "<sha256_prefix>"
researched_at: "<ISO-8601 UTC timestamp>"
sources_used: ["repo_miner", "warehouse_metadata", "query_history"]
---

# `<fully_qualified_name>`

## Grain & Primary Key
- **Row grain:** One row per `<entity / composite key>`
- **Aggregation warning:** `<e.g., Do NOT SUM(order_total_usd) directly; use SUM(net_item_revenue_usd) or deduplicate by order_id>`

## Cost & Partition Guardrails
- **Size / freshness:** `<row_count> rows, <size>, last updated <timestamp>`
- **Partition / cluster keys:** `<e.g., Filter on order_date (partition); cluster by country, user_id>`

## Canonical Joins
- `JOIN <other_table> ON <join_predicate>` _(seen in N queries)_

## Standard Filters (Tribal Rules)
- `<predicate>` _(seen in N/M queries — why it matters)_

## Column Notes & Trap Columns
| Column | Type | Null % | Usage | Notes / Traps |
| :--- | :--- | :---: | :---: | :--- |
| `<col>` | `<type>` | `<pct>` | `<high/low/unused>` | `<meaning or deprecation warning>` |

## Upstream Lineage & References
- **Defined in:** `<path/to/model.sql>`
- **Upstream tables:** `<list>`
- **Example queries in repo:** `<file:line citations>`

<!-- human-notes:start -->
## Human Notes
_Add team-specific caveats, backfill notes, or owner contacts here. Preserved automatically when TableCompass refreshes this dossier._
<!-- human-notes:end -->
```
