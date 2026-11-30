"""Watermark incremental load: first run, replay, and a late-arriving order.

These tests build their own batches. They do not run the mart quality checks.
"""

import os
import sqlite3

import pytest

import incremental


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SAMPLES = os.path.join(ROOT, "data", "samples", "incremental")


def order(order_id, order_date, status, updated_at, customer_id="7"):
    return {
        "order_id": order_id,
        "customer_id": customer_id,
        "order_date": order_date,
        "status": status,
        "updated_at": updated_at,
    }


def _count(conn, table):
    return conn.execute("SELECT COUNT(*) FROM {}".format(table)).fetchone()[0]


def _statuses(conn):
    return dict(conn.execute("SELECT order_id, status FROM raw_orders"))


def test_first_run_loads_every_row_and_stores_the_watermark():
    conn = sqlite3.connect(":memory:")
    try:
        result = incremental.load_batch(
            conn,
            "orders",
            [
                order("1", "2024-06-01", "completed", "2024-06-02T00:00:00"),
                order("2", "2024-07-01", "pending", "2024-07-02T00:00:00"),
                # Arrives last, but its updated_at is the earliest. Watermark is the max.
                order("3", "2024-05-01", "completed", "2024-05-02T00:00:00"),
            ],
        )
        assert result["applied"] == 3
        assert result["skipped"] == 0
        assert result["watermark_before"] is None
        assert result["watermark_after"] == "2024-07-02T00:00:00"
        assert _count(conn, "raw_orders") == 3
        assert incremental.get_watermark(conn, "orders") == "2024-07-02T00:00:00"
        stored = conn.execute(
            "SELECT rows_applied, loaded_at FROM load_watermarks WHERE source = 'orders'"
        ).fetchone()
        assert stored[0] == 3
        assert stored[1].endswith("Z")
        # The other source is untouched.
        assert incremental.get_watermark(conn, "order_items") is None
    finally:
        conn.close()


def test_repeat_run_does_not_duplicate_or_apply_a_stale_update():
    conn = sqlite3.connect(":memory:")
    try:
        original = [
            order("1", "2024-06-01", "completed", "2024-06-02T00:00:00"),
            order("2", "2024-06-02", "pending", "2024-06-03T00:00:00"),
        ]
        incremental.load_batch(conn, "orders", original)
        # Same updated_at, different status. This is a replay, not a correction.
        stale = [
            order("1", "2024-06-01", "cancelled", "2024-06-02T00:00:00"),
            order("2", "2024-06-02", "cancelled", "2024-06-03T00:00:00"),
        ]
        again = incremental.load_batch(conn, "orders", stale)
        assert again["applied"] == 0
        assert again["skipped"] == 2
        assert again["watermark_before"] == "2024-06-03T00:00:00"
        assert again["watermark_after"] == "2024-06-03T00:00:00"
        assert _count(conn, "raw_orders") == 2
        assert _statuses(conn) == {"1": "completed", "2": "pending"}
        distinct = conn.execute(
            "SELECT COUNT(DISTINCT order_id) FROM raw_orders"
        ).fetchone()[0]
        assert distinct == 2
    finally:
        conn.close()


def test_late_arriving_row_is_merged_once():
    """An order dated in May can show up after the June batch.

    The watermark column is updated_at. The May order is new to us, so it
    is inserted. The June order is in the same file with its old updated_at
    and must stay as it was, one row.
    """
    conn = sqlite3.connect(":memory:")
    try:
        incremental.load_batch(
            conn,
            "orders",
            [
                order("1", "2024-06-01", "completed", "2024-06-02T00:00:00"),
                order("2", "2024-06-02", "completed", "2024-06-02T00:00:00"),
            ],
        )
        result = incremental.load_batch(
            conn,
            "orders",
            [
                order("1", "2024-06-01", "cancelled", "2024-06-02T00:00:00"),
                order("3", "2024-05-20", "completed", "2024-06-04T08:00:00"),
            ],
        )
        assert result["applied"] == 1
        assert result["skipped"] == 1
        assert result["watermark_after"] == "2024-06-04T08:00:00"
        rows = conn.execute(
            "SELECT order_id, order_date, status FROM raw_orders ORDER BY order_id"
        ).fetchall()
        assert rows == [
            ("1", "2024-06-01", "completed"),
            ("2", "2024-06-02", "completed"),
            ("3", "2024-05-20", "completed"),
        ]
    finally:
        conn.close()


def test_newer_updated_at_overwrites_the_row():
    conn = sqlite3.connect(":memory:")
    try:
        incremental.load_batch(
            conn,
            "orders",
            [order("1", "2024-06-01", "pending", "2024-06-02T00:00:00")],
        )
        result = incremental.load_batch(
            conn,
            "orders",
            [order("1", "2024-06-01", "completed", "2024-06-05T09:30:00")],
        )
        assert result["applied"] == 1
        assert result["skipped"] == 0
        assert result["watermark_after"] == "2024-06-05T09:30:00"
        assert _count(conn, "raw_orders") == 1
        stored = conn.execute(
            "SELECT status, updated_at FROM raw_orders WHERE order_id = '1'"
        ).fetchone()
        assert stored == ("completed", "2024-06-05T09:30:00")
    finally:
        conn.close()


def test_empty_batch_does_not_write_a_watermark():
    conn = sqlite3.connect(":memory:")
    try:
        result = incremental.load_batch(conn, "orders", [])
        assert result["applied"] == 0
        assert result["skipped"] == 0
        assert result["watermark_after"] is None
        assert incremental.get_watermark(conn, "orders") is None
    finally:
        conn.close()


def test_bad_updated_at_does_not_move_the_watermark():
    conn = sqlite3.connect(":memory:")
    try:
        incremental.load_batch(
            conn,
            "orders",
            [order("1", "2024-06-01", "completed", "2024-06-02T00:00:00")],
        )
        with pytest.raises(ValueError, match="updated_at"):
            incremental.load_batch(
                conn,
                "orders",
                [order("2", "2024-06-03", "completed", "2024-06-03")],
            )
        assert incremental.get_watermark(conn, "orders") == "2024-06-02T00:00:00"
        assert _count(conn, "raw_orders") == 1
    finally:
        conn.close()


def test_duplicate_key_in_a_batch_is_rejected():
    conn = sqlite3.connect(":memory:")
    try:
        incremental.load_batch(
            conn,
            "orders",
            [order("1", "2024-06-01", "completed", "2024-06-02T00:00:00")],
        )
        with pytest.raises(ValueError, match="duplicate order_id"):
            incremental.load_batch(
                conn,
                "orders",
                [
                    order("4", "2024-06-04", "completed", "2024-06-05T00:00:00"),
                    order("4", "2024-06-04", "cancelled", "2024-06-05T01:00:00"),
                ],
            )
        assert _count(conn, "raw_orders") == 1
        assert incremental.get_watermark(conn, "orders") == "2024-06-02T00:00:00"
    finally:
        conn.close()


def test_loaded_orders_still_pass_through_staging():
    conn = sqlite3.connect(":memory:")
    try:
        incremental.load_batch(
            conn,
            "orders",
            [
                order("1001", "2024-06-01", "Completed", "2024-06-02T00:00:00"),
                order("1003", "2024-05-18", "completed", "2024-06-04T08:00:00"),
            ],
        )
        path = os.path.join(ROOT, "sql", "staging", "stg_orders.sql")
        with open(path) as handle:
            conn.executescript(handle.read())
        got = conn.execute(
            "SELECT order_id, order_date, status FROM stg_orders ORDER BY order_id"
        ).fetchall()
        assert got == [
            (1001, "2024-06-01", "completed"),
            (1003, "2024-05-18", "completed"),
        ]
    finally:
        conn.close()


def test_sample_batches_cover_replay_correction_and_a_late_order(tmp_path, capsys):
    db_path = str(tmp_path / "warehouse.sqlite")
    batch_1 = os.path.join(SAMPLES, "batch_1")
    batch_2 = os.path.join(SAMPLES, "batch_2")

    assert incremental.main(["--db", db_path, "--batch-dir", batch_1]) == 0
    assert incremental.main(["--db", db_path, "--batch-dir", batch_2]) == 0

    conn = sqlite3.connect(db_path)
    try:
        assert _count(conn, "raw_orders") == 3
        assert _count(conn, "raw_order_items") == 3
        assert incremental.get_watermark(conn, "orders") == "2024-06-04T08:00:00"
        assert incremental.get_watermark(conn, "order_items") == "2024-06-04T08:00:00"
        assert _statuses(conn)["1001"] == "completed"
        assert _statuses(conn)["1002"] == "completed"
        late = conn.execute(
            "SELECT order_date FROM raw_orders WHERE order_id = '1003'"
        ).fetchone()
        assert late == ("2024-05-18",)
        items = conn.execute(
            "SELECT order_item_id FROM raw_order_items ORDER BY order_item_id"
        ).fetchall()
        assert items == [("5001",), ("5002",), ("5003",)]
    finally:
        conn.close()

    # batch_1 is now entirely behind the watermark, including the pending
    # version of order 1002. Replaying it must not revert that correction.
    assert incremental.main(["--db", db_path, "--batch-dir", batch_1]) == 0
    out = capsys.readouterr().out
    assert "orders       applied     0" in out
    assert "order_items  applied     0" in out

    conn = sqlite3.connect(db_path)
    try:
        assert _count(conn, "raw_orders") == 3
        assert _statuses(conn)["1002"] == "completed"
        assert incremental.get_watermark(conn, "orders") == "2024-06-04T08:00:00"
    finally:
        conn.close()


def test_cli_missing_batch_dir(tmp_path, capsys):
    code = incremental.main(
        ["--db", str(tmp_path / "warehouse.sqlite"), "--batch-dir", str(tmp_path / "missing")]
    )
    assert code == 1
    assert "No batch directory" in capsys.readouterr().out
