"""Merge order batches into the raw tables by watermark.

ingest.py is a full refresh: it drops raw_* and reloads every CSV. This
module is the other load. A row is applied only when its updated_at is
strictly newer than the watermark stored for that source, then the row is
upserted on its business key.

    python3 src/incremental.py --batch-dir data/samples/incremental/batch_1

updated_at is when the extract produced the row (YYYY-MM-DDTHH:MM:SS),
which sorts correctly as text. A late order whose order_date is already
behind the rows in the warehouse still merges, as long as the extract
that carried it is newer than the watermark. Replaying a batch applies
nothing.

Watermarks live in the load_watermarks table in the same SQLite file. The
upserts and the watermark update commit together.
"""

import argparse
import csv
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

DEFAULT_DB = os.path.join(os.path.dirname(__file__), "..", "warehouse.sqlite")

# Fixed-width so a text comparison matches chronological order.
UPDATED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

SOURCES = {
    "orders": {
        "filename": "orders.csv",
        "table": "raw_orders",
        "key": "order_id",
        "mark": "updated_at",
        "columns": ["order_id", "customer_id", "order_date", "status", "updated_at"],
    },
    "order_items": {
        "filename": "order_items.csv",
        "table": "raw_order_items",
        "key": "order_item_id",
        "mark": "updated_at",
        "columns": [
            "order_item_id",
            "order_id",
            "product_id",
            "quantity",
            "unit_price",
            "updated_at",
        ],
    },
}


def _check_ident(name):
    if not _IDENT_RE.match(name):
        raise ValueError("bad SQL identifier {!r}".format(name))
    return name


def _ensure_watermark_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS load_watermarks (
            source TEXT PRIMARY KEY,
            watermark TEXT NOT NULL,
            rows_applied INTEGER NOT NULL,
            loaded_at TEXT NOT NULL
        )
        """
    )


def _ensure_target(conn, spec):
    table = _check_ident(spec["table"])
    key = _check_ident(spec["key"])
    columns = [_check_ident(column) for column in spec["columns"]]

    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if not exists:
        defs = []
        for column in columns:
            if column == key:
                defs.append("{} TEXT PRIMARY KEY".format(column))
            else:
                defs.append("{} TEXT".format(column))
        conn.execute("CREATE TABLE {} ({})".format(table, ", ".join(defs)))
        return

    have = {row[1] for row in conn.execute("PRAGMA table_info({})".format(table))}
    for column in columns:
        if column not in have:
            conn.execute(
                "ALTER TABLE {} ADD COLUMN {} TEXT".format(table, column)
            )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_{}_{} ON {} ({})".format(
            table, key, table, key
        )
    )


def get_watermark(conn, source):
    """Return the stored watermark for a source, or None before the first load."""
    if source not in SOURCES:
        raise ValueError("unknown source {!r}".format(source))
    _ensure_watermark_table(conn)
    row = conn.execute(
        "SELECT watermark FROM load_watermarks WHERE source = ?",
        (source,),
    ).fetchone()
    if row is None:
        return None
    return row[0]


def _normalize_row(spec, row):
    table = spec["table"]
    normalized = {}
    for column in spec["columns"]:
        if column not in row or row[column] is None:
            raise ValueError("{} row is missing {}".format(table, column))
        value = str(row[column]).strip()
        if value == "":
            raise ValueError("{} row has an empty {}".format(table, column))
        normalized[column] = value

    mark = normalized[spec["mark"]]
    if not UPDATED_AT_RE.match(mark):
        raise ValueError(
            "{} {} must look like YYYY-MM-DDTHH:MM:SS, got {!r}".format(
                table, spec["mark"], mark
            )
        )
    return normalized


def _reject_duplicate_keys(spec, rows):
    seen = set()
    key = spec["key"]
    for row in rows:
        value = row[key]
        if value in seen:
            raise ValueError(
                "{} batch has duplicate {} {!r}".format(spec["table"], key, value)
            )
        seen.add(value)


def _upsert(conn, spec, rows):
    columns = spec["columns"]
    assignments = ", ".join(
        "{} = excluded.{}".format(column, column)
        for column in columns
        if column != spec["key"]
    )
    sql = (
        "INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
        "ON CONFLICT({key}) DO UPDATE SET {assignments}"
    ).format(
        table=spec["table"],
        columns=", ".join(columns),
        placeholders=", ".join(["?"] * len(columns)),
        key=spec["key"],
        assignments=assignments,
    )
    conn.executemany(
        sql, [tuple(row[column] for column in columns) for row in rows]
    )


def _write_watermark(conn, source, watermark, rows_applied):
    loaded_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """
        INSERT INTO load_watermarks (source, watermark, rows_applied, loaded_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(source) DO UPDATE SET
            watermark = excluded.watermark,
            rows_applied = excluded.rows_applied,
            loaded_at = excluded.loaded_at
        """,
        (source, watermark, rows_applied, loaded_at),
    )


def load_batch(conn, source, rows):
    """Merge one batch for a known source. Commits.

    rows is an iterable of mappings keyed by the source columns. Returns
    applied, skipped, watermark_before, and watermark_after. applied counts
    rows that passed the watermark filter, including in-place updates.
    """
    if source not in SOURCES:
        raise ValueError("unknown source {!r}".format(source))
    spec = SOURCES[source]
    normalized = [_normalize_row(spec, row) for row in rows]
    _reject_duplicate_keys(spec, normalized)

    _ensure_watermark_table(conn)
    _ensure_target(conn, spec)
    before = get_watermark(conn, source)

    mark = spec["mark"]
    applied_rows = []
    skipped = 0
    for row in normalized:
        if before is None or row[mark] > before:
            applied_rows.append(row)
        else:
            skipped += 1

    after = before
    try:
        if applied_rows:
            _upsert(conn, spec, applied_rows)
            after = max(row[mark] for row in applied_rows)
            _write_watermark(conn, source, after, len(applied_rows))
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "source": source,
        "applied": len(applied_rows),
        "skipped": skipped,
        "watermark_before": before,
        "watermark_after": after,
    }


def read_batch_csv(path, columns):
    """Read a batch CSV. Extra columns are ignored. Missing ones are an error."""
    with open(path, newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames or []
        missing = [column for column in columns if column not in fieldnames]
        if missing:
            raise ValueError(
                "{} is missing column(s): {}".format(path, ", ".join(missing))
            )
        return [
            {column: row.get(column) for column in columns} for row in reader
        ]


def _jobs_from_args(args):
    if args.batch_dir:
        if args.source or args.csv:
            raise ValueError("Pass --batch-dir or --source with --csv, not both.")
        if not os.path.isdir(args.batch_dir):
            raise ValueError("No batch directory at {}".format(args.batch_dir))
        jobs = []
        for source, spec in SOURCES.items():
            path = os.path.join(args.batch_dir, spec["filename"])
            if os.path.exists(path):
                jobs.append((source, path))
        if not jobs:
            raise ValueError(
                "No orders.csv or order_items.csv in {}".format(args.batch_dir)
            )
        return jobs
    if args.source and args.csv:
        return [(args.source, args.csv)]
    raise ValueError("Pass --batch-dir, or --source with --csv.")


def main(argv=None):
    """Load a batch into the warehouse. Return 0 on success, 1 on a bad batch."""
    parser = argparse.ArgumentParser(
        description="Merge an order batch newer than the stored watermark."
    )
    parser.add_argument(
        "--db",
        default=DEFAULT_DB,
        help="SQLite warehouse (default: warehouse.sqlite next to the repo root)",
    )
    parser.add_argument(
        "--batch-dir",
        help="Directory containing orders.csv and/or order_items.csv",
    )
    parser.add_argument(
        "--source",
        choices=sorted(SOURCES),
        help="One source to load. Use with --csv.",
    )
    parser.add_argument("--csv", help="Batch CSV for --source.")
    args = parser.parse_args(argv)

    try:
        jobs = _jobs_from_args(args)
        conn = sqlite3.connect(args.db)
        try:
            for source, path in jobs:
                rows = read_batch_csv(path, SOURCES[source]["columns"])
                result = load_batch(conn, source, rows)
                watermark = result["watermark_after"] or "(none)"
                print(
                    "  {:<12} applied {:>5}  skipped {:>5}  watermark {}".format(
                        source, result["applied"], result["skipped"], watermark
                    )
                )
        finally:
            conn.close()
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
