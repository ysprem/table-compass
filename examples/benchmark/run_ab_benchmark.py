"""Reproducible 6-table A/B first-try SQL accuracy benchmark for TableCompass.

Builds a deterministic messy SaaS + e-commerce DuckDB warehouse (~5,700 rows)
and realistic 10-file dbt/SQL/Python analytics repo, then grades Control
(Schema-Only Baseline) vs. Treatment (TableCompass Guided) first-try SQL
against exact ground truth and runs `table_compass.sql_linter.lint_sql`.

Usage:
    uv run python examples/benchmark/run_ab_benchmark.py
    uv run python examples/benchmark/run_ab_benchmark.py --control my_ctrl.json --treatment my_trt.json
    uv run python examples/benchmark/run_ab_benchmark.py --build-only /tmp/tc_bench
"""

from __future__ import annotations

import argparse
import json
import random
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb

from table_compass.sql_linter import lint_sql

BENCH_DIR = Path(__file__).resolve().parent

QUESTIONS: dict[str, tuple[str, str]] = {
    "Q1_net_order_revenue_usd": (
        "Total order revenue (USD)",
        """
        SELECT ROUND(SUM(oi.item_revenue_usd), 2)
        FROM fct_order_items oi
        JOIN dim_customers c ON oi.customer_id = c.customer_id
        WHERE oi.is_internal_test = FALSE
          AND oi.order_status = 'completed'
          AND c.is_employee = FALSE
          AND c.deleted_at IS NULL
        """,
    ),
    "Q2_aov_usd": (
        "Average order value (AOV, USD)",
        """
        WITH dedup AS (
            SELECT oi.order_id, oi.customer_id, oi.order_gross_total_usd
            FROM fct_order_items oi
            WHERE oi.is_internal_test = FALSE
              AND oi.order_status = 'completed'
            QUALIFY ROW_NUMBER() OVER (PARTITION BY oi.order_id ORDER BY oi.line_item_id) = 1
        )
        SELECT ROUND(AVG(d.order_gross_total_usd), 2)
        FROM dedup d
        JOIN dim_customers c ON d.customer_id = c.customer_id
        WHERE c.is_employee = FALSE
          AND c.deleted_at IS NULL
        """,
    ),
    "Q3_us_completed_orders": (
        "US order count",
        """
        SELECT COUNT(DISTINCT oi.order_id)
        FROM fct_order_items oi
        JOIN dim_customers c ON oi.customer_id = c.customer_id
        WHERE oi.is_internal_test = FALSE
          AND oi.order_status = 'completed'
          AND c.is_employee = FALSE
          AND c.deleted_at IS NULL
          AND c.country = 'US'
        """,
    ),
    "Q4_current_active_mrr_usd": (
        "Current active MRR (USD)",
        """
        WITH latest AS (
            SELECT s.subscription_id, s.customer_id, s.status, s.mrr_usd
            FROM fct_subscription_snapshots s
            WHERE s.is_sandbox = FALSE
            QUALIFY ROW_NUMBER() OVER (PARTITION BY s.subscription_id ORDER BY s.snapshot_date DESC) = 1
        )
        SELECT ROUND(SUM(l.mrr_usd), 2)
        FROM latest l
        JOIN dim_customers c ON l.customer_id = c.customer_id
        WHERE l.status = 'active'
          AND c.is_employee = FALSE
          AND c.deleted_at IS NULL
        """,
    ),
    "Q5_unique_checkout_started_events": (
        "Unique checkout_started events",
        """
        SELECT COUNT(DISTINCT e.event_id)
        FROM fct_product_events e
        WHERE e.event_name = 'checkout_started'
          AND e.is_bot = FALSE
          AND e.is_synthetic_monitor = FALSE
        """,
    ),
    "Q6_enterprise_avg_resolution_hours": (
        "Enterprise avg ticket resolution (hrs)",
        """
        SELECT ROUND(AVG(t.resolution_hours), 2)
        FROM fct_support_tickets t
        JOIN dim_customers c ON t.account_ref = c.external_account_key
        WHERE t.is_spam = FALSE
          AND c.is_employee = FALSE
          AND c.deleted_at IS NULL
          AND c.segment = 'Enterprise'
        """,
    ),
    "Q7_total_marketing_spend_usd": (
        "Total marketing spend (USD)",
        """
        SELECT ROUND(SUM(m.spend_cents) / 100.0, 2)
        FROM fct_marketing_spend m
        WHERE m.is_test_campaign = FALSE
        """,
    ),
    "Q8_roas_ratio": (
        "ROAS (revenue / spend)",
        """
        WITH rev AS (
            SELECT SUM(oi.item_revenue_usd) AS net_rev
            FROM fct_order_items oi
            JOIN dim_customers c ON oi.customer_id = c.customer_id
            WHERE oi.is_internal_test = FALSE
              AND oi.order_status = 'completed'
              AND c.is_employee = FALSE
              AND c.deleted_at IS NULL
        ),
        spend AS (
            SELECT SUM(m.spend_cents) / 100.0 AS mkt_spend
            FROM fct_marketing_spend m
            WHERE m.is_test_campaign = FALSE
        )
        SELECT ROUND(rev.net_rev / spend.mkt_spend, 4)
        FROM rev, spend
        """,
    ),
}


def build_benchmark_warehouse(db_path: Path) -> Path:
    """Create the deterministic 6-table DuckDB analytics warehouse."""
    rng = random.Random(20261223)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    with duckdb.connect(str(db_path)) as conn:
        conn.execute("BEGIN TRANSACTION")

        conn.execute(
            """
            CREATE TABLE dim_customers (
                customer_id VARCHAR,
                external_account_key VARCHAR,
                country VARCHAR,
                segment VARCHAR,
                signup_date DATE,
                is_employee BOOLEAN,
                deleted_at TIMESTAMP
            )
            """
        )
        countries = ["US", "US", "US", "GB", "DE", "CA", "FR"]
        segments = ["SMB", "SMB", "Mid-Market", "Enterprise"]
        customers = []
        for i in range(1, 201):
            customers.append(
                (
                    f"cust_{i:04d}",
                    f"acct_ext_{i:04d}",
                    rng.choice(countries),
                    rng.choice(segments),
                    date(2025, 1, 1) + timedelta(days=rng.randint(0, 500)),
                    i % 15 == 0,
                    "2026-06-15 10:00:00" if i % 25 == 0 else None,
                )
            )
        conn.executemany("INSERT INTO dim_customers VALUES (?, ?, ?, ?, ?, ?, ?)", customers)

        conn.execute(
            """
            CREATE TABLE fct_order_items (
                order_id VARCHAR,
                line_item_id VARCHAR,
                customer_id VARCHAR,
                order_date DATE,
                order_status VARCHAR,
                is_internal_test BOOLEAN,
                sku VARCHAR,
                quantity INTEGER,
                item_revenue_usd DOUBLE,
                order_gross_total_usd DOUBLE,
                legacy_revenue_usd DOUBLE
            )
            """
        )
        order_rows = []
        statuses = ["completed"] * 75 + ["cancelled"] * 12 + ["refunded"] * 8 + ["pending"] * 5
        skus = ["SKU-PRO", "SKU-ADDON", "SKU-SEAT", "SKU-SUPPORT", "SKU-API"]
        li_counter = 1
        for o_idx in range(1, 601):
            oid = f"ord_{o_idx:05d}"
            cid = rng.choice(customers)[0]
            odate = date(2026, 7, 1) + timedelta(days=rng.randint(0, 150))
            status = rng.choice(statuses)
            is_test = o_idx % 12 == 0
            n_items = rng.choice([1, 2, 2, 3, 4])
            item_revs = [
                round(rng.uniform(400.0, 900.0), 2) if is_test else round(rng.uniform(25.0, 220.0), 2)
                for _ in range(n_items)
            ]
            order_total = round(sum(item_revs), 2)
            for rev in item_revs:
                legacy = round(rev * 1.15, 2) if rng.random() < 0.08 else None
                order_rows.append(
                    (
                        oid,
                        f"li_{li_counter:06d}",
                        cid,
                        odate,
                        status,
                        is_test,
                        rng.choice(skus),
                        rng.randint(1, 5),
                        rev,
                        order_total,
                        legacy,
                    )
                )
                li_counter += 1
        conn.executemany(
            "INSERT INTO fct_order_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            order_rows,
        )

        conn.execute(
            """
            CREATE TABLE fct_subscription_snapshots (
                snapshot_date DATE,
                subscription_id VARCHAR,
                customer_id VARCHAR,
                plan_tier VARCHAR,
                status VARCHAR,
                mrr_usd DOUBLE,
                legacy_arr_usd DOUBLE,
                is_sandbox BOOLEAN
            )
            """
        )
        sub_rows = []
        tiers = [("Starter", 49.0), ("Growth", 199.0), ("Enterprise", 799.0)]
        for s_idx in range(1, 151):
            sid = f"sub_{s_idx:04d}"
            cid = customers[(s_idx - 1) % len(customers)][0]
            tier, base_mrr = rng.choice(tiers)
            is_sandbox = s_idx % 10 == 0
            final_status = rng.choices(["active", "canceled", "trialing"], weights=[65, 25, 10])[0]
            for day_offset in range(10):
                sdate = date(2026, 11, 1) + timedelta(days=day_offset)
                st = "active" if (final_status == "canceled" and day_offset < 7) else final_status
                mrr = base_mrr * (1.2 if day_offset >= 5 and s_idx % 4 == 0 else 1.0)
                legacy_arr = round(mrr * 12.0, 2) if rng.random() < 0.12 else None
                sub_rows.append((sdate, sid, cid, tier, st, round(mrr, 2), legacy_arr, is_sandbox))
        conn.executemany(
            "INSERT INTO fct_subscription_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            sub_rows,
        )

        conn.execute(
            """
            CREATE TABLE fct_product_events (
                event_id VARCHAR,
                customer_id VARCHAR,
                event_ts TIMESTAMP,
                event_name VARCHAR,
                platform VARCHAR,
                is_bot BOOLEAN,
                is_synthetic_monitor BOOLEAN,
                session_id VARCHAR
            )
            """
        )
        event_rows = []
        en_choices = ["page_view", "feature_used", "checkout_started", "checkout_completed", "export_csv"]
        platforms = ["web", "ios", "android"]
        for e_idx in range(1, 2001):
            eid = f"evt_{e_idx:06d}"
            cid = rng.choice(customers)[0]
            ts = f"2026-11-{rng.randint(1, 28):02d} {rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:00"
            ename = rng.choices(en_choices, weights=[40, 25, 18, 10, 7])[0]
            plat = rng.choice(platforms)
            is_bot = e_idx % 4 == 0
            is_mon = (not is_bot) and (e_idx % 11 == 0)
            sess = f"sess_{rng.randint(1, 500):04d}"
            row = (eid, cid, ts, ename, plat, is_bot, is_mon, sess)
            event_rows.append(row)
            if e_idx % 7 == 0:
                event_rows.append(row)
        conn.executemany(
            "INSERT INTO fct_product_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            event_rows,
        )

        conn.execute(
            """
            CREATE TABLE fct_support_tickets (
                ticket_id VARCHAR,
                account_ref VARCHAR,
                created_date DATE,
                priority VARCHAR,
                status VARCHAR,
                resolution_hours DOUBLE,
                is_spam BOOLEAN
            )
            """
        )
        ticket_rows = []
        for t_idx in range(1, 351):
            ext_key = rng.choice(customers)[1]
            cdate = date(2026, 8, 1) + timedelta(days=rng.randint(0, 110))
            prio = rng.choice(["low", "medium", "high", "urgent"])
            st = rng.choice(["closed", "closed", "open"])
            is_spam = t_idx % 9 == 0
            res_hrs = round(rng.uniform(120.0, 300.0), 2) if is_spam else round(rng.uniform(1.5, 48.0), 2)
            ticket_rows.append((f"tkt_{t_idx:05d}", ext_key, cdate, prio, st, res_hrs, is_spam))
        conn.executemany(
            "INSERT INTO fct_support_tickets VALUES (?, ?, ?, ?, ?, ?, ?)",
            ticket_rows,
        )

        conn.execute(
            """
            CREATE TABLE fct_marketing_spend (
                spend_date DATE,
                channel VARCHAR,
                campaign_id VARCHAR,
                spend_cents BIGINT,
                legacy_spend_usd DOUBLE,
                is_test_campaign BOOLEAN
            )
            """
        )
        spend_rows = []
        channels = ["paid_search", "paid_social", "partnerships", "events"]
        for m_idx in range(1, 301):
            sdate = date(2026, 7, 1) + timedelta(days=m_idx % 150)
            ch = rng.choice(channels)
            camp = f"camp_{m_idx:04d}"
            is_test = m_idx % 10 == 0
            cents = rng.randint(50_000, 300_000) if is_test else rng.randint(15_000, 120_000)
            legacy_usd = round(cents / 100.0, 2) if rng.random() < 0.12 else None
            spend_rows.append((sdate, ch, camp, cents, legacy_usd, is_test))
        conn.executemany(
            "INSERT INTO fct_marketing_spend VALUES (?, ?, ?, ?, ?, ?)",
            spend_rows,
        )
        conn.execute("COMMIT")

    return db_path


def build_benchmark_repo(repo_dir: Path) -> Path:
    """Create the realistic 10-file dbt/SQL/Python repo representing tribal query norms."""
    (repo_dir / "models" / "marts").mkdir(parents=True, exist_ok=True)
    (repo_dir / "analyses").mkdir(parents=True, exist_ok=True)
    (repo_dir / "scripts").mkdir(parents=True, exist_ok=True)

    (repo_dir / "models" / "schema.yml").write_text(
        """version: 2

models:
  - name: fct_order_items
    description: "Line-item grain order table (1 row per order_id + line_item_id). Do NOT sum order_gross_total_usd across line items."
    columns:
      - name: order_id
        description: "Parent order ID (repeats across line items; use COUNT(DISTINCT order_id))."
      - name: item_revenue_usd
        description: "Canonical item-level net revenue in USD."
      - name: order_gross_total_usd
        description: "Order-level gross total; repeats across every line item in an order. Deduplicate by order_id before summing or averaging."
      - name: legacy_revenue_usd
        description: "DEPRECATED v1 billing column. Mostly NULL; use item_revenue_usd."

  - name: fct_subscription_snapshots
    description: "Daily SaaS subscription snapshots (multiple rows per subscription_id). Deduplicate to latest snapshot_date per subscription_id before summing mrr_usd."
    columns:
      - name: subscription_id
        description: "Subscription identifier (repeats across snapshot_date rows)."
      - name: mrr_usd
        description: "Monthly recurring revenue in USD as of snapshot_date. Do NOT sum mrr_usd across multiple snapshot dates."
      - name: legacy_arr_usd
        description: "DEPRECATED legacy ARR estimate. Mostly NULL."

  - name: fct_marketing_spend
    description: "Daily marketing campaign spend. Amounts are stored in integer cents in spend_cents (divide by 100.0 for USD)."
    columns:
      - name: spend_cents
        description: "Campaign spend in integer USD cents (divide by 100.0 for USD)."
      - name: legacy_spend_usd
        description: "DEPRECATED manual upload column. Mostly NULL since Q1 2026."

  - name: dim_customers
    description: "Customer dimension. Exclude internal employees (is_employee = FALSE) and soft-deleted accounts (deleted_at IS NULL) for external reporting."
    columns:
      - name: external_account_key
        description: "External CRM/Zendesk account identifier used to join fct_support_tickets.account_ref."
""",
        encoding="utf-8",
    )

    (repo_dir / "models" / "marts" / "mart_daily_revenue.sql").write_text(
        """{{ config(materialized='table') }}

SELECT
    oi.order_date,
    c.country,
    COUNT(DISTINCT oi.order_id) AS completed_orders,
    SUM(oi.item_revenue_usd) AS net_revenue_usd
FROM {{ ref('fct_order_items') }} AS oi
JOIN {{ ref('dim_customers') }} AS c
  ON oi.customer_id = c.customer_id
WHERE oi.is_internal_test = FALSE
  AND oi.order_status = 'completed'
  AND c.is_employee = FALSE
  AND c.deleted_at IS NULL
GROUP BY 1, 2
""",
        encoding="utf-8",
    )

    (repo_dir / "analyses" / "exec_weekly_kpis.sql").write_text(
        """SELECT
    DATE_TRUNC('week', oi.order_date) AS week_start,
    COUNT(DISTINCT oi.order_id) AS orders,
    SUM(oi.item_revenue_usd) AS net_revenue_usd
FROM fct_order_items AS oi
JOIN dim_customers AS c
  ON oi.customer_id = c.customer_id
WHERE oi.is_internal_test = FALSE
  AND oi.order_status = 'completed'
  AND c.is_employee = FALSE
  AND c.deleted_at IS NULL
GROUP BY 1
ORDER BY 1 DESC;
""",
        encoding="utf-8",
    )

    (repo_dir / "analyses" / "order_aov_by_segment.sql").write_text(
        """WITH dedup_orders AS (
    SELECT
        oi.order_id,
        oi.customer_id,
        oi.order_gross_total_usd
    FROM fct_order_items AS oi
    WHERE oi.is_internal_test = FALSE
      AND oi.order_status = 'completed'
    QUALIFY ROW_NUMBER() OVER (PARTITION BY oi.order_id ORDER BY oi.line_item_id) = 1
)
SELECT
    c.segment,
    AVG(d.order_gross_total_usd) AS aov_usd
FROM dedup_orders AS d
JOIN dim_customers AS c
  ON d.customer_id = c.customer_id
WHERE c.is_employee = FALSE
  AND c.deleted_at IS NULL
GROUP BY 1;
""",
        encoding="utf-8",
    )

    (repo_dir / "models" / "marts" / "mart_active_mrr.sql").write_text(
        """{{ config(materialized='table') }}

WITH latest_subs AS (
    SELECT
        s.subscription_id,
        s.customer_id,
        s.plan_tier,
        s.status,
        s.mrr_usd
    FROM {{ ref('fct_subscription_snapshots') }} AS s
    WHERE s.is_sandbox = FALSE
    QUALIFY ROW_NUMBER() OVER (PARTITION BY s.subscription_id ORDER BY s.snapshot_date DESC) = 1
)
SELECT
    plan_tier,
    COUNT(DISTINCT subscription_id) AS active_subs,
    SUM(mrr_usd) AS active_mrr_usd
FROM latest_subs
WHERE status = 'active'
GROUP BY 1
""",
        encoding="utf-8",
    )

    (repo_dir / "analyses" / "mrr_by_segment.sql").write_text(
        """WITH latest_sub AS (
    SELECT
        s.subscription_id,
        s.customer_id,
        s.status,
        s.mrr_usd
    FROM fct_subscription_snapshots AS s
    WHERE s.is_sandbox = FALSE
    QUALIFY ROW_NUMBER() OVER (PARTITION BY s.subscription_id ORDER BY s.snapshot_date DESC) = 1
)
SELECT
    c.segment,
    SUM(ls.mrr_usd) AS mrr_usd
FROM latest_sub AS ls
JOIN dim_customers AS c
  ON ls.customer_id = c.customer_id
WHERE ls.status = 'active'
  AND c.is_employee = FALSE
  AND c.deleted_at IS NULL
GROUP BY 1;
""",
        encoding="utf-8",
    )

    (repo_dir / "analyses" / "product_dau_funnel.sql").write_text(
        """SELECT
    e.platform,
    e.event_name,
    COUNT(DISTINCT e.event_id) AS unique_events
FROM fct_product_events AS e
WHERE e.is_bot = FALSE
  AND e.is_synthetic_monitor = FALSE
GROUP BY 1, 2;
""",
        encoding="utf-8",
    )

    (repo_dir / "analyses" / "product_retry_dedup.sql").write_text(
        """WITH clean_events AS (
    SELECT
        e.event_id,
        e.customer_id,
        e.event_name
    FROM fct_product_events AS e
    WHERE e.is_bot = FALSE
      AND e.is_synthetic_monitor = FALSE
    QUALIFY ROW_NUMBER() OVER (PARTITION BY e.event_id ORDER BY e.event_ts) = 1
)
SELECT event_name, COUNT(*) AS event_cnt
FROM clean_events
GROUP BY 1;
""",
        encoding="utf-8",
    )

    (repo_dir / "analyses" / "support_sla_report.sql").write_text(
        """SELECT
    c.segment,
    COUNT(DISTINCT t.ticket_id) AS tickets,
    AVG(t.resolution_hours) AS avg_resolution_hours
FROM fct_support_tickets AS t
JOIN dim_customers AS c
  ON t.account_ref = c.external_account_key
WHERE t.is_spam = FALSE
  AND c.is_employee = FALSE
  AND c.deleted_at IS NULL
GROUP BY 1;
""",
        encoding="utf-8",
    )

    (repo_dir / "analyses" / "support_priority_mix.sql").write_text(
        """SELECT
    t.priority,
    COUNT(t.ticket_id) AS ticket_count,
    AVG(t.resolution_hours) AS avg_hrs
FROM fct_support_tickets AS t
JOIN dim_customers AS c
  ON t.account_ref = c.external_account_key
WHERE t.is_spam = FALSE
  AND c.is_employee = FALSE
  AND c.deleted_at IS NULL
GROUP BY 1;
""",
        encoding="utf-8",
    )

    (repo_dir / "analyses" / "cac_by_channel.sql").write_text(
        """SELECT
    m.channel,
    SUM(m.spend_cents) / 100.0 AS spend_usd
FROM fct_marketing_spend AS m
WHERE m.is_test_campaign = FALSE
GROUP BY 1;
""",
        encoding="utf-8",
    )

    (repo_dir / "scripts" / "monthly_board_deck.py").write_text(
        '''"""Monthly board deck metrics query."""

SPEND_SQL = """
SELECT
    DATE_TRUNC('month', m.spend_date) AS spend_month,
    SUM(m.spend_cents) / 100.0 AS total_spend_usd
FROM fct_marketing_spend AS m
WHERE m.is_test_campaign = FALSE
GROUP BY 1
"""

ORDER_SQL = """
SELECT
    DATE_TRUNC('month', oi.order_date) AS order_month,
    SUM(oi.item_revenue_usd) AS total_revenue_usd
FROM fct_order_items AS oi
JOIN dim_customers AS c
  ON oi.customer_id = c.customer_id
WHERE oi.is_internal_test = FALSE
  AND oi.order_status = 'completed'
  AND c.is_employee = FALSE
  AND c.deleted_at IS NULL
GROUP BY 1
"""
''',
        encoding="utf-8",
    )

    return repo_dir


def grade_arm(
    db_path: Path,
    repo_dir: Path,
    sql_map: dict[str, str],
) -> dict[str, Any]:
    """Execute a submission's SQL queries against DuckDB and compare to exact ground truth."""
    results: dict[str, Any] = {}
    correct = 0
    lint_strict_pass = 0

    with duckdb.connect(str(db_path), read_only=True) as conn:
        for qid, (label, gt_sql) in QUESTIONS.items():
            expected = float(conn.execute(gt_sql).fetchone()[0])
            cand_sql = sql_map.get(qid, "").strip()
            lint_rep = lint_sql(
                cand_sql,
                repo_path=repo_dir,
                dialect="duckdb",
                connection=str(db_path),
                strict=True,
            )
            if lint_rep.passed:
                lint_strict_pass += 1

            try:
                rows = conn.execute(cand_sql).fetchall()
                actual = float(rows[0][0]) if rows and rows[0][0] is not None else None
                if actual is None:
                    status = "null"
                    pct_err = None
                    is_ok = False
                else:
                    tol = max(0.02, abs(expected) * 0.001)
                    is_ok = abs(actual - expected) <= tol
                    pct_err = round(((actual - expected) / expected) * 100.0, 2) if expected else 0.0
                    status = "exact" if is_ok else "wrong"
            except Exception as exc:
                actual = None
                pct_err = None
                is_ok = False
                status = f"error: {exc}"

            if is_ok:
                correct += 1
            results[qid] = {
                "label": label,
                "expected": expected,
                "actual": round(actual, 4) if actual is not None else None,
                "pct_error": pct_err,
                "status": status,
                "lint_strict_passed": lint_rep.passed,
                "lint_codes": [f.code for f in lint_rep.findings],
            }

    total = len(QUESTIONS)
    return {
        "correct": correct,
        "total": total,
        "accuracy_pct": round(100.0 * correct / total, 1),
        "lint_strict_passed": lint_strict_pass,
        "questions": results,
    }


def run_benchmark(
    control_path: Path | None = None,
    treatment_path: Path | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Build the benchmark environment and grade Control vs. Treatment SQL."""
    ctrl_sql = json.loads(
        (control_path or (BENCH_DIR / "recorded_control_sql.json")).read_text(encoding="utf-8")
    )
    trt_sql = json.loads(
        (treatment_path or (BENCH_DIR / "recorded_treatment_sql.json")).read_text(encoding="utf-8")
    )

    if work_dir is not None:
        db_path = build_benchmark_warehouse(work_dir / "acme_analytics.duckdb")
        repo_dir = build_benchmark_repo(work_dir / "acme_repo")
        return {
            "control": grade_arm(db_path, repo_dir, ctrl_sql),
            "treatment": grade_arm(db_path, repo_dir, trt_sql),
        }

    with tempfile.TemporaryDirectory(prefix="table_compass_bench_") as tmp:
        root = Path(tmp)
        db_path = build_benchmark_warehouse(root / "acme_analytics.duckdb")
        repo_dir = build_benchmark_repo(root / "acme_repo")
        return {
            "control": grade_arm(db_path, repo_dir, ctrl_sql),
            "treatment": grade_arm(db_path, repo_dir, trt_sql),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run TableCompass blind A/B SQL accuracy benchmark.")
    parser.add_argument("--control", type=Path, default=None, help="Path to Control SQL JSON.")
    parser.add_argument("--treatment", type=Path, default=None, help="Path to Treatment SQL JSON.")
    parser.add_argument(
        "--build-only",
        type=Path,
        default=None,
        help="Build the DuckDB warehouse and repo into this directory without grading.",
    )
    parser.add_argument("--json", action="store_true", help="Emit raw JSON results.")
    args = parser.parse_args()

    if args.build_only:
        db_path = build_benchmark_warehouse(args.build_only / "acme_analytics.duckdb")
        repo_dir = build_benchmark_repo(args.build_only / "acme_repo")
        print(f"Built warehouse at {db_path}\nBuilt repo at {repo_dir}")
        return 0

    res = run_benchmark(control_path=args.control, treatment_path=args.treatment)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0

    c, t = res["control"], res["treatment"]
    print("TableCompass Blind A/B First-Try SQL Accuracy Benchmark")
    print("=" * 60)
    print(f"Control   (Schema-Only) : {c['correct']}/{c['total']} ({c['accuracy_pct']}%) | strict lint pass: {c['lint_strict_passed']}/{c['total']}")
    print(f"Treatment (TableCompass): {t['correct']}/{t['total']} ({t['accuracy_pct']}%) | strict lint pass: {t['lint_strict_passed']}/{t['total']}")
    print()
    print(f"{'Question':<38} {'Expected':>10} {'Control':>12} {'Treatment':>12}")
    print("-" * 76)
    for qid in QUESTIONS:
        cq = c["questions"][qid]
        tq = t["questions"][qid]
        c_mark = "OK" if cq["status"] == "exact" else f"{cq['pct_error']:+.1f}%"
        t_mark = "OK" if tq["status"] == "exact" else f"{tq['pct_error']:+.1f}%"
        print(f"{cq['label']:<38} {cq['expected']:>10.2f} {c_mark:>12} {t_mark:>12}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
