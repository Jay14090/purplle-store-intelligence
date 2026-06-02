"""
Sales CSV loader.

Reads the sales CSV provided by the store and populates the `sales` table.
The CSV column mapping is defined in store_profile.yaml so different stores
can use different column names without code changes.

Idempotent: truncates and reloads on every call. Safe to re-run.

Edge cases handled:
  - Missing values become NULL
  - Numeric amounts that fail to parse are stored as NULL
  - Date+time get combined into ISO timestamp
  - Duplicate (invoice_id, order_id) rows are merged via PRIMARY KEY conflict
"""
import csv
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional


def _safe_float(v) -> Optional[float]:
    """Parse a value to float, returning None on failure."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _safe_str(v) -> Optional[str]:
    """Strip and return string, or None if empty."""
    if v is None:
        return None
    s = str(v).strip()
    return s if s else None


def _combine_datetime(date_str: str, time_str: str,
                       date_fmt: str, time_fmt: str) -> Optional[str]:
    """Combine date + time strings into an ISO 8601 timestamp."""
    if not date_str or not time_str:
        return None
    try:
        d = datetime.strptime(date_str.strip(), date_fmt).date()
        t = datetime.strptime(time_str.strip(), time_fmt).time()
        return datetime.combine(d, t).isoformat()
    except ValueError:
        return None


def truncate_sales(conn: sqlite3.Connection) -> None:
    """Wipe the sales table for a clean reload."""
    conn.execute("DELETE FROM sales;")


def load_sales_csv(conn: sqlite3.Connection,
                   csv_path: str,
                   columns_map: dict,
                   date_format: str,
                   time_format: str) -> dict:
    """
    Load a sales CSV into the sales table.

    columns_map maps logical column names (invoice_id, order_id, etc.)
    to the actual CSV column headers used by this store's data.

    Returns a summary dict with counts.
    """
    if not Path(csv_path).exists():
        return {
            "loaded": 0,
            "skipped": 0,
            "error": "csv_not_found",
            "csv_path": csv_path,
        }

    truncate_sales(conn)

    col_invoice = columns_map.get("invoice_id", "invoice_number")
    col_order = columns_map.get("order_id", "order_id")
    col_date = columns_map.get("timestamp_date", "order_date")
    col_time = columns_map.get("timestamp_time", "order_time")
    col_salesperson_id = columns_map.get("salesperson_id", "salesperson_id")
    col_salesperson_name = columns_map.get("salesperson_name", "salesperson_name")
    col_amount = columns_map.get("amount", "total_amount")
    col_store_id = columns_map.get("store_id", "store_id")

    n_loaded = 0
    n_skipped = 0
    rows_to_insert = []
    seen_keys = set()

    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        missing_cols = [c for c in [col_invoice, col_order, col_date, col_time]
                        if c not in (reader.fieldnames or [])]
        if missing_cols:
            return {
                "loaded": 0,
                "skipped": 0,
                "error": "missing_required_columns",
                "missing": missing_cols,
                "available": reader.fieldnames,
            }

        for row in reader:
            invoice_id = _safe_str(row.get(col_invoice))
            order_id = _safe_str(row.get(col_order))
            if not invoice_id and not order_id:
                n_skipped += 1
                continue

            # Build PK and dedupe within the file
            key = (invoice_id or "", order_id or "")
            if key in seen_keys:
                continue
            seen_keys.add(key)

            sale_time = _combine_datetime(
                row.get(col_date, ""),
                row.get(col_time, ""),
                date_format,
                time_format,
            )
            if sale_time is None:
                n_skipped += 1
                continue

            rows_to_insert.append({
                "invoice_id": invoice_id or "",
                "order_id": order_id or "",
                "store_id": _safe_str(row.get(col_store_id)),
                "sale_time": sale_time,
                "salesperson_id": _safe_str(row.get(col_salesperson_id)),
                "salesperson_name": _safe_str(row.get(col_salesperson_name)),
                "amount": _safe_float(row.get(col_amount)),
            })
            n_loaded += 1

    if rows_to_insert:
        conn.executemany("""
            INSERT OR REPLACE INTO sales (
                invoice_id, order_id, store_id, sale_time,
                salesperson_id, salesperson_name, amount
            ) VALUES (
                :invoice_id, :order_id, :store_id, :sale_time,
                :salesperson_id, :salesperson_name, :amount
            )
        """, rows_to_insert)

    return {
        "loaded": n_loaded,
        "skipped": n_skipped,
        "unique_invoices_seen": len(seen_keys),
    }


def get_sales_summary(conn: sqlite3.Connection) -> dict:
    """Aggregate metrics from the sales table."""
    row = conn.execute("""
        SELECT
            COUNT(*) AS total_rows,
            COUNT(DISTINCT invoice_id) AS unique_invoices,
            COUNT(DISTINCT salesperson_id) AS unique_salespersons,
            SUM(amount) AS gross_amount,
            MIN(sale_time) AS earliest_sale,
            MAX(sale_time) AS latest_sale
        FROM sales
    """).fetchone()
    if row is None or row["total_rows"] == 0:
        return {"total_rows": 0}
    return {
        "total_rows": row["total_rows"],
        "unique_invoices": row["unique_invoices"],
        "unique_salespersons": row["unique_salespersons"],
        "gross_amount": round(row["gross_amount"] or 0.0, 2),
        "earliest_sale": row["earliest_sale"],
        "latest_sale": row["latest_sale"],
    }