"""The page queries rely on these indexes; without them every page load scans
the event table once per candidate account (seconds, not milliseconds)."""
from local_calendar import db


def _indexes(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA index_list('{table}')")}


def test_lookup_indexes_exist(tmp_path):
    conn = db.connect(tmp_path / "calendar.db")
    assert "ix_event_post" in _indexes(conn, "event")
    assert "ix_post_attributed" in _indexes(conn, "source_post")
    assert "ix_web_item_event" in _indexes(conn, "web_item")


def test_pending_count_uses_indexes(tmp_path):
    conn = db.connect(tmp_path / "calendar.db")
    plan = " | ".join(r[3] for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT a.handle, (SELECT COUNT(DISTINCT e.id) FROM source_post p "
        "JOIN event e ON e.post_id=p.post_id WHERE p.attributed_handle = a.handle) "
        "FROM account a"))
    assert "ix_post_attributed" in plan
    assert "SCAN e" not in plan
