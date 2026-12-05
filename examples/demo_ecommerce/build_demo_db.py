"""Build the bundled DuckDB demo warehouse for TableCompass.

Demonstrates 3 real-world analytical traps that naive Text-to-SQL gets wrong:
1. Grain trap: `order_line_items` has 1 row per (order_id, line_item_id), while
   `order_total_usd` repeats the full order total on every line item.
2. Filter trap: internal QA/test rows (`is_internal_test = TRUE`) and cancelled
   orders (`order_status != 'completed'`) inflate revenue if not filtered out.
3. Deprecated column trap: `legacy_gross_revenue` is mostly NULL / deprecated;
   analysts use `net_item_revenue_usd`.
"""

from __future__ import annotations

from pathlib import Path

import duckdb


def build_demo_db(db_path: Path | None = None) -> Path:
    target = db_path or (Path(__file__).resolve().parent / "warehouse.duckdb")
    if target.exists():
        target.unlink()

    with duckdb.connect(str(target)) as conn:
        conn.execute(
            """
            CREATE TABLE dim_users (
                user_id VARCHAR,
                signup_date DATE,
                country VARCHAR,
                is_employee BOOLEAN
            );

            INSERT INTO dim_users VALUES
                ('u_001', DATE '2026-01-10', 'US', FALSE),
                ('u_002', DATE '2026-02-14', 'GB', FALSE),
                ('u_003', DATE '2026-03-01', 'US', TRUE),
                ('u_004', DATE '2026-04-20', 'DE', FALSE);

            CREATE TABLE order_line_items (
                order_id VARCHAR,
                line_item_id VARCHAR,
                user_id VARCHAR,
                order_date DATE,
                order_status VARCHAR,
                is_internal_test BOOLEAN,
                sku VARCHAR,
                net_item_revenue_usd DOUBLE,
                order_total_usd DOUBLE,
                legacy_gross_revenue DOUBLE
            );

            INSERT INTO order_line_items VALUES
                -- Real completed multi-item order (order_total_usd = 150 repeated on 2 rows!)
                ('ord_100', 'li_1', 'u_001', DATE '2026-11-01', 'completed', FALSE, 'SKU-A', 100.0, 150.0, NULL),
                ('ord_100', 'li_2', 'u_001', DATE '2026-11-01', 'completed', FALSE, 'SKU-B',  50.0, 150.0, NULL),
                -- Real completed single-item order
                ('ord_101', 'li_3', 'u_002', DATE '2026-11-02', 'completed', FALSE, 'SKU-A',  80.0,  80.0, NULL),
                -- Cancelled order (should be excluded)
                ('ord_102', 'li_4', 'u_004', DATE '2026-11-02', 'cancelled', FALSE, 'SKU-C', 200.0, 200.0, NULL),
                -- Internal QA load-test order (should be excluded)
                ('ord_103', 'li_5', 'u_003', DATE '2026-11-03', 'completed', TRUE,  'SKU-A', 500.0, 500.0, 999.0),
                -- Real completed 3-item order (order_total_usd = 120 repeated on 3 rows!)
                ('ord_104', 'li_6', 'u_004', DATE '2026-11-04', 'completed', FALSE, 'SKU-A',  40.0, 120.0, NULL),
                ('ord_104', 'li_7', 'u_004', DATE '2026-11-04', 'completed', FALSE, 'SKU-B',  40.0, 120.0, NULL),
                ('ord_104', 'li_8', 'u_004', DATE '2026-11-04', 'completed', FALSE, 'SKU-D',  40.0, 120.0, NULL);
            """
        )
    return target


if __name__ == "__main__":
    out = build_demo_db()
    print(f"Built demo warehouse at {out}")
