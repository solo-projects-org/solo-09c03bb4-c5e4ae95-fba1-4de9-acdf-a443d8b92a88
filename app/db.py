"""SQLite 持久层：闰秒表版本、读数、日档交付与补交队列。"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

from .leap_seconds import (
    LeapTable,
    LeapTableError,
    affected_gps_segments,
    segment_day_span,
    validate_entries,
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA = """
CREATE TABLE IF NOT EXISTS leap_tables (
    id           INTEGER PRIMARY KEY,
    version      INTEGER NOT NULL UNIQUE,
    entries_json TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    is_active    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS leap_active (
    only_id  INTEGER PRIMARY KEY CHECK (only_id = 1),
    table_id INTEGER NOT NULL REFERENCES leap_tables(id)
);

CREATE TABLE IF NOT EXISTS readings (
    gps_seconds INTEGER PRIMARY KEY,
    water_level REAL    NOT NULL,
    imported_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    id         INTEGER PRIMARY KEY,
    day        TEXT    NOT NULL,
    table_id   INTEGER NOT NULL REFERENCES leap_tables(id),
    created_at TEXT    NOT NULL,
    item_count INTEGER NOT NULL,
    csv_path   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deliveries_day ON deliveries(day);

CREATE TABLE IF NOT EXISTS delivery_items (
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    row_order   INTEGER NOT NULL,
    gps_seconds INTEGER NOT NULL,
    utc_label   TEXT    NOT NULL,
    water_level REAL    NOT NULL,
    PRIMARY KEY (delivery_id, gps_seconds)
);

CREATE TABLE IF NOT EXISTS redelivery_queue (
    day       TEXT PRIMARY KEY,
    reason    TEXT NOT NULL,
    queued_at TEXT NOT NULL
);
"""


class Database:
    def __init__(self, db_path: str, csv_dir: str):
        self.db_path = db_path
        self.csv_dir = Path(csv_dir)
        self.csv_dir.mkdir(parents=True, exist_ok=True)
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---- 闰秒表 ---------------------------------------------------------

    def active_table_row(self) -> sqlite3.Row | None:
        return self.conn.execute(
            """
            SELECT t.* FROM leap_tables t
            JOIN leap_active a ON a.table_id = t.id
            WHERE a.only_id = 1
            """
        ).fetchone()

    def active_leap_table(self) -> LeapTable | None:
        row = self.active_table_row()
        if row is None:
            return None
        return LeapTable.from_entries(json.loads(row["entries_json"]))

    def replace_leap_table(self, raw_entries: object) -> dict:
        """整表更正：校验通过才落库；无效抛 LeapTableError，原表保持不变。"""
        events = validate_entries(raw_entries)  # 先校验，任何写库之前失败即原样保留
        new_table = LeapTable(events)

        old_row = self.active_table_row()
        old_table = (
            LeapTable.from_entries(json.loads(old_row["entries_json"]))
            if old_row is not None
            else LeapTable(())
        )
        next_version = (
            self.conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM leap_tables"
            ).fetchone()["v"]
        )
        cur = self.conn.execute(
            "INSERT INTO leap_tables(version, entries_json, created_at, is_active) "
            "VALUES (?, ?, ?, 1)",
            (next_version, json.dumps(new_table.to_entries()), _now()),
        )
        new_id = cur.lastrowid
        if old_row is not None:
            self.conn.execute(
                "UPDATE leap_tables SET is_active=0 WHERE id=?", (old_row["id"],)
            )
        self.conn.execute(
            "INSERT INTO leap_active(only_id, table_id) VALUES(1, ?) "
            "ON CONFLICT(only_id) DO UPDATE SET table_id=excluded.table_id",
            (new_id,),
        )

        queued = self._queue_swap_impact(old_table, new_table)
        self.conn.commit()
        return {
            "version": next_version,
            "table_id": new_id,
            "entries": new_table.to_entries(),
            "redelivery_queued": queued,
        }

    def _queue_swap_impact(self, old: LeapTable, new: LeapTable) -> list[str]:
        """只查交付元数据找出受影响的已交付日，不扫描历史 CSV 内容。"""
        delivered_days = [
            r["day"]
            for r in self.conn.execute(
                "SELECT DISTINCT day FROM deliveries ORDER BY day"
            )
        ]
        if not delivered_days:
            return []

        queued: list[str] = []
        for lo, hi in affected_gps_segments(old, new):
            start_day, end_day = segment_day_span(old, new, lo, hi)
            for day_str in delivered_days:
                if day_str < start_day.isoformat():
                    continue
                if end_day is not None and day_str > end_day.isoformat():
                    continue
                if self._enqueue(day_str, "leap_table_replaced"):
                    queued.append(day_str)
        return sorted(set(queued))

    def _enqueue(self, day_str: str, reason: str) -> bool:
        """入队；已在队列中返回 False。"""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO redelivery_queue(day, reason, queued_at) "
            "VALUES(?, ?, ?)",
            (day_str, reason, _now()),
        )
        return cur.rowcount > 0

    # ---- 读数导入 -------------------------------------------------------

    def import_readings(self, batch: list[dict]) -> dict:
        table = self.active_leap_table()
        inserted = updated = 0
        touched_days: set[str] = set()

        for item in batch:
            gps = item["gps_seconds"]
            level = item["water_level"]
            existed = self.conn.execute(
                "SELECT 1 FROM readings WHERE gps_seconds=?", (gps,)
            ).fetchone()
            self.conn.execute(
                "INSERT INTO readings(gps_seconds, water_level, imported_at) "
                "VALUES(?, ?, ?) "
                "ON CONFLICT(gps_seconds) DO UPDATE SET water_level=excluded.water_level, "
                "imported_at=excluded.imported_at",
                (gps, level, _now()),
            )
            if existed:
                updated += 1
            else:
                inserted += 1
            if table is not None:
                touched_days.add(table.utc_day(gps).isoformat())

        queued: list[str] = []
        if table is not None:
            for day_str in touched_days:
                if self._delivery_exists(day_str) and self._delivery_out_of_date(
                    day_str, table
                ):
                    if self._enqueue(day_str, "readings_changed"):
                        queued.append(day_str)
        self.conn.commit()
        return {
            "received": len(batch),
            "inserted": inserted,
            "updated": updated,
            "redelivery_queued": sorted(queued),
            "note": None
            if table is not None
            else "尚无生效闰秒表，读数已按原始 GPS 秒保存，补交核对将在建表后进行",
        }

    def list_readings(self, limit: int = 500) -> list[dict]:
        rows = self.conn.execute(
            "SELECT gps_seconds, water_level, imported_at FROM readings "
            "ORDER BY gps_seconds LIMIT ?",
            (limit,),
        ).fetchall()
        result = [dict(r) for r in rows]
        table = self.active_leap_table()
        if table is not None:
            for r in result:
                r["utc_timestamp"] = table.format_utc(r["gps_seconds"])
        return result

    # ---- 日档交付 -------------------------------------------------------

    def _delivery_exists(self, day_str: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM deliveries WHERE day=? LIMIT 1", (day_str,)
        ).fetchone() is not None

    def _latest_delivery(self, day_str: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM deliveries WHERE day=? ORDER BY id DESC LIMIT 1",
            (day_str,),
        ).fetchone()

    def _current_day_rows(self, day_str: str, table: LeapTable) -> list[sqlite3.Row]:
        target = date.fromisoformat(day_str)
        start, end = table.day_gps_range(target)
        return self.conn.execute(
            "SELECT gps_seconds, water_level FROM readings "
            "WHERE gps_seconds >= ? AND gps_seconds < ? ORDER BY gps_seconds",
            (start, end),
        ).fetchall()

    def _delivery_out_of_date(self, day_str: str, table: LeapTable) -> bool:
        """与该日最近一次交付比对：读数增减或 UTC 时刻变化即为过期。

        仅水位数值变化不列入补交（GPS 秒集合与 UTC 标签均未变）。
        """
        latest = self._latest_delivery(day_str)
        if latest is None:
            return False
        stored = self.conn.execute(
            "SELECT gps_seconds, utc_label FROM delivery_items WHERE delivery_id=?",
            (latest["id"],),
        ).fetchall()
        current_rows = self._current_day_rows(day_str, table)

        if len(stored) != len(current_rows):
            return True
        stored_map = {r["gps_seconds"]: r["utc_label"] for r in stored}
        for row in current_rows:
            gps = row["gps_seconds"]
            if gps not in stored_map:
                return True
            if stored_map[gps] != table.format_utc(gps):
                return True
        return False

    def deliver_day(self, day_str: str) -> dict:
        try:
            date.fromisoformat(day_str)
        except ValueError as exc:
            raise ValueError(f"非法日期 {day_str!r}，应为 YYYY-MM-DD") from exc

        table_row = self.active_table_row()
        if table_row is None:
            raise RuntimeError("尚无生效闰秒表，无法换算交付")
        table = LeapTable.from_entries(json.loads(table_row["entries_json"]))

        rows = self._current_day_rows(day_str, table)
        cur = self.conn.execute(
            "INSERT INTO deliveries(day, table_id, created_at, item_count, csv_path) "
            "VALUES(?, ?, ?, ?, '')",
            (day_str, table_row["id"], _now(), len(rows)),
        )
        delivery_id = cur.lastrowid

        csv_path = self.csv_dir / f"delivery_{delivery_id}_{day_str}.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["gps_seconds", "utc_timestamp", "water_level"])
            for order, row in enumerate(rows):
                utc_label = table.format_utc(row["gps_seconds"])
                writer.writerow([row["gps_seconds"], utc_label, row["water_level"]])
                self.conn.execute(
                    "INSERT INTO delivery_items(delivery_id, row_order, gps_seconds, "
                    "utc_label, water_level) VALUES(?, ?, ?, ?, ?)",
                    (
                        delivery_id,
                        order,
                        row["gps_seconds"],
                        utc_label,
                        row["water_level"],
                    ),
                )
        self.conn.execute(
            "UPDATE deliveries SET csv_path=? WHERE id=?",
            (str(csv_path), delivery_id),
        )
        self.conn.execute("DELETE FROM redelivery_queue WHERE day=?", (day_str,))
        self.conn.commit()

        return {
            "delivery_id": delivery_id,
            "day": day_str,
            "table_version": table_row["version"],
            "item_count": len(rows),
            "empty": len(rows) == 0,
            "csv_path": str(csv_path),
            "queued_after": bool(
                self.conn.execute(
                    "SELECT 1 FROM redelivery_queue WHERE day=?", (day_str,)
                ).fetchone()
            ),
        }

    def latest_delivery_view(self, day_str: str) -> dict | None:
        latest = self._latest_delivery(day_str)
        if latest is None:
            return None
        table_row = self.conn.execute(
            "SELECT version FROM leap_tables WHERE id=?", (latest["table_id"],)
        ).fetchone()
        return {
            "delivery_id": latest["id"],
            "day": latest["day"],
            "table_version": table_row["version"],
            "created_at": latest["created_at"],
            "item_count": latest["item_count"],
            "csv_path": latest["csv_path"],
        }

    def list_deliveries(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT d.* FROM deliveries d JOIN (SELECT day, MAX(id) AS max_id "
            "FROM deliveries GROUP BY day) m ON m.max_id = d.id ORDER BY d.day"
        ).fetchall()
        views = []
        for r in rows:
            view = self.latest_delivery_view(r["day"])
            if view:
                views.append(view)
        return views

    def read_latest_csv(self, day_str: str) -> str | None:
        latest = self._latest_delivery(day_str)
        if latest is None:
            return None
        path = Path(latest["csv_path"])
        if path.exists():
            return path.read_text(encoding="utf-8")
        # 磁盘文件缺失时从入库明细重建（原始 GPS 秒与 UTC 标签都在库里）
        items = self.conn.execute(
            "SELECT gps_seconds, utc_label, water_level FROM delivery_items "
            "WHERE delivery_id=? ORDER BY row_order",
            (latest["id"],),
        ).fetchall()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["gps_seconds", "utc_timestamp", "water_level"])
        for it in items:
            writer.writerow([it["gps_seconds"], it["utc_label"], it["water_level"]])
        return buf.getvalue()

    # ---- 补交队列 -------------------------------------------------------

    def list_redeliveries(self) -> list[dict]:
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT day, reason, queued_at FROM redelivery_queue ORDER BY day"
            ).fetchall()
        ]
