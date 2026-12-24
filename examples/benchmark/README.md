# TableCompass Blind A/B First-Try SQL Accuracy Benchmark

This self-contained, zero-cloud benchmark measures **first-try analytical SQL accuracy** on a realistic 6-table SaaS & e-commerce DuckDB warehouse (~5,700 rows) paired with a 10-file dbt/SQL/Python repository.

## Methodology

- **Warehouse (6 tables):** `fct_order_items` (line-item grain), `dim_customers` (employees + soft-deleted rows), `fct_subscription_snapshots` (10-day snapshot grain), `fct_product_events` (bots, synthetic monitors, retry duplicates), `fct_support_tickets` (joins via `account_ref = external_account_key`), and `fct_marketing_spend` (integer cents + test campaigns).
- **Same-model blind A/B protocol:** Two fresh agent sessions with zero prior context answered the same **8 natural stakeholder questions** (no filter hints in the prompts, and neither arm executed its final SQL against DuckDB to iterate):
  - **Control (Schema-Only Baseline):** Given only the 6 table `DESCRIBE` schemas.
  - **Treatment (TableCompass):** Ran `table-compass research` + `table-compass lint --strict` before submitting its first-try SQL.

## Recorded Results

| Arm | Exact First-Try Accuracy | SQL Syntax Errors | Strict `table-compass lint` Pass |
| :--- | :---: | :---: | :---: |
| **Control (Schema-Only Baseline)** | **2 / 8 (25.0%)** | 0 | 2 / 8 |
| **Treatment (TableCompass)** | **7 / 8 (87.5%)** | 0 | **8 / 8** |

Every Control failure executed cleanly with **0 SQL syntax errors**, silently returning plausible-looking numbers off by up to **+4.0%** because it missed the team's `dim_customers.deleted_at IS NULL` exclusion across 6 of 8 queries. On Q4, two repo files disagreed on whether total active MRR joins `dim_customers`; Treatment faithfully matched `mart_active_mrr.sql`.

## Reproduce Locally

```bash
# Re-run the deterministic warehouse + grader on the recorded blind submissions
uv run python examples/benchmark/run_ab_benchmark.py

# Or materialize the warehouse & repo into /tmp/tc_bench to test your own agent/model
uv run python examples/benchmark/run_ab_benchmark.py --build-only /tmp/tc_bench
uv run python examples/benchmark/run_ab_benchmark.py --control my_ctrl.json --treatment my_trt.json
```
