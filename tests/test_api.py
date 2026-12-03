"""端到端 API 测试：跨闰秒取档、空表交付、整表更正与补交清单。"""

import csv
import io

from app.leap_seconds import LeapTable


def leap_gps(table_entries: list[dict], target_date: str) -> int:
    table = LeapTable.from_entries(table_entries)
    for event in table.events:
        if event.day.isoformat() == target_date:
            return event.leap_gps_second
    raise KeyError(target_date)


def put_table(client, entries):
    r = client.put("/leap-table", json={"entries": entries})
    assert r.status_code == 200, r.text
    return r.json()


def test_health_before_table(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["active_leap_table_version"] is None


def test_invalid_table_rejected_and_old_table_kept(client):
    ok = put_table(client, [{"date": "2016-12-31", "offset": 1}])
    assert ok["version"] == 1

    bad = client.put("/leap-table", json={"entries": [{"date": "2016-12-31", "offset": 0}]})
    assert bad.status_code == 400

    current = client.get("/leap-table/active").json()
    assert current["version"] == 1
    assert current["entries"] == [{"date": "2016-12-31", "offset": 1}]


def test_import_before_table_keeps_raw_seconds(client):
    r = client.post("/readings/import", json={"readings": [
        {"gps_seconds": 100, "water_level": 1.5},
    ]})
    assert r.status_code == 200
    assert r.json()["inserted"] == 1
    assert r.json()["note"] is not None
    # 建表后读数仍在，且能换算
    put_table(client, [{"date": "2016-12-31", "offset": 1}])
    rows = client.get("/readings").json()["readings"]
    assert rows[0]["gps_seconds"] == 100
    assert rows[0]["utc_timestamp"].endswith("Z")


def test_delivery_requires_table(client):
    r = client.post("/deliveries/2016-12-31")
    assert r.status_code == 409


def test_cross_leap_delivery_contains_60_and_belongs_to_day(client):
    entries = [{"date": "2016-12-31", "offset": 1}]
    put_table(client, entries)
    leap = leap_gps(entries, "2016-12-31")

    r = client.post("/readings/import", json={"readings": [
        {"gps_seconds": leap - 1, "water_level": 2.1},   # 23:59:59
        {"gps_seconds": leap, "water_level": 2.2},       # 23:59:60
        {"gps_seconds": leap + 1, "water_level": 2.3},   # 次日 00:00:00
    ]})
    assert r.status_code == 200

    d = client.post("/deliveries/2016-12-31").json()
    assert d["item_count"] == 2  # 60 归当天，次日 00:00 不在
    assert d["empty"] is False

    text = client.get("/deliveries/2016-12-31/csv").text
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["gps_seconds", "utc_timestamp", "water_level"]
    data = rows[1:]
    assert data[0][1] == "2016-12-31T23:59:59Z"
    assert data[1][1] == "2016-12-31T23:59:60Z"  # 闰秒标签保留
    assert int(data[1][0]) == leap               # 原始 GPS 秒保留

    # 次日档只含 00:00:00 那一条
    d2 = client.post("/deliveries/2017-01-01").json()
    assert d2["item_count"] == 1
    text2 = client.get("/deliveries/2017-01-01/csv").text
    assert "2017-01-01T00:00:00Z" in text2
    assert "23:59:60" not in text2


def test_empty_day_delivers_header_only_csv(client):
    put_table(client, [{"date": "2016-12-31", "offset": 1}])
    d = client.post("/deliveries/2015-01-01").json()
    assert d["empty"] is True
    assert d["item_count"] == 0
    text = client.get("/deliveries/2015-01-01/csv").text
    assert text.strip() == "gps_seconds,utc_timestamp,water_level"


def test_import_addition_queues_delivered_day_and_refetch_clears(client):
    entries = [{"date": "2016-12-31", "offset": 1}]
    put_table(client, entries)
    leap = leap_gps(entries, "2016-12-31")
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": leap - 1, "water_level": 2.1},
    ]})
    client.post("/deliveries/2016-12-31")
    assert client.get("/redeliveries").json()["queue"] == []

    # 新增一条当天读数 -> 入补交清单
    r = client.post("/readings/import", json={"readings": [
        {"gps_seconds": leap, "water_level": 2.2},
    ]})
    queue = client.get("/redeliveries").json()["queue"]
    assert [q["day"] for q in queue] == ["2016-12-31"]
    assert queue[0]["reason"] == "readings_changed"

    # 重取后销项
    d = client.post("/deliveries/2016-12-31").json()
    assert d["item_count"] == 2
    assert client.get("/redeliveries").json()["queue"] == []
    # 最近一次交付已更新
    latest = client.get("/deliveries/2016-12-31").json()
    assert latest["delivery_id"] == d["delivery_id"]


def test_water_level_only_change_does_not_queue(client):
    entries = [{"date": "2016-12-31", "offset": 1}]
    put_table(client, entries)
    leap = leap_gps(entries, "2016-12-31")
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": leap - 1, "water_level": 2.1},
    ]})
    client.post("/deliveries/2016-12-31")

    r = client.post("/readings/import", json={"readings": [
        {"gps_seconds": leap - 1, "water_level": 9.9},  # 同 GPS 秒，仅水位变
    ]})
    assert r.json()["updated"] == 1
    assert client.get("/redeliveries").json()["queue"] == []


def test_swap_table_queues_affected_delivered_days_only(client):
    entries_v1 = [{"date": "2016-12-31", "offset": 1}]
    put_table(client, entries_v1)
    leap1 = leap_gps(entries_v1, "2016-12-31")
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": leap1 - 1, "water_level": 2.1},
        {"gps_seconds": leap1, "water_level": 2.2},
        {"gps_seconds": leap1 + 1, "water_level": 2.3},
    ]})
    client.post("/deliveries/2016-12-31")
    client.post("/deliveries/2017-01-01")

    # 远在闰秒之前、映射不变的一天也交付（空表），不应入队
    client.post("/deliveries/2015-06-01")

    # 换表：闰秒日期更正到 2017-06-30
    entries_v2 = [{"date": "2017-06-30", "offset": 1}]
    swap = client.put("/leap-table", json={"entries": entries_v2})
    assert swap.status_code == 200 or swap.status_code == 200
    body = swap.json()
    assert body["version"] == 2
    queued = body["redelivery_queued"]
    # 2015-06-01 映射未变，不在清单；受影响的两个已交付日在清单
    assert "2015-06-01" not in queued
    assert set(queued) == {"2016-12-31", "2017-01-01"}

    # 按现行表重取 2016-12-31：原 :60 读数此刻不再属于该日
    d = client.post("/deliveries/2016-12-31").json()
    text = client.get("/deliveries/2016-12-31/csv").text
    assert "23:59:60" not in text
    remaining = [q["day"] for q in client.get("/redeliveries").json()["queue"]]
    assert "2016-12-31" not in remaining
    assert "2017-01-01" in remaining

    client.post("/deliveries/2017-01-01")
    assert client.get("/redeliveries").json()["queue"] == []


def test_swap_to_identical_table_queues_nothing(client):
    entries = [{"date": "2016-12-31", "offset": 1}]
    put_table(client, entries)
    leap = leap_gps(entries, "2016-12-31")
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": leap - 1, "water_level": 2.1},
    ]})
    client.post("/deliveries/2016-12-31")
    body = client.put("/leap-table", json={"entries": entries}).json()
    assert body["redelivery_queued"] == []
    assert client.get("/redeliveries").json()["queue"] == []


def test_import_validation(client):
    put_table(client, [{"date": "2016-12-31", "offset": 1}])
    r = client.post("/readings/import", json={"readings": [
        {"gps_seconds": -1, "water_level": 1.0},
    ]})
    assert r.status_code == 422
    r2 = client.post("/readings/import", json={"readings": []})
    assert r2.status_code == 422


def test_delivery_idempotent_repeat_creates_new_version(client):
    entries = [{"date": "2016-12-31", "offset": 1}]
    put_table(client, entries)
    leap = leap_gps(entries, "2016-12-31")
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": leap - 1, "water_level": 2.1},
    ]})
    first = client.post("/deliveries/2016-12-31").json()
    second = client.post("/deliveries/2016-12-31").json()
    assert second["delivery_id"] > first["delivery_id"]
    listing = client.get("/deliveries").json()["deliveries"]
    assert len(listing) == 1  # 每天只列最近一次
    assert listing[0]["delivery_id"] == second["delivery_id"]


def test_utc_label_change_on_swap_is_detected(client):
    # 两次交付后换表，使同一天既有读数的 UTC 时刻整体平移 1 秒
    entries_v1 = [{"date": "2016-12-31", "offset": 1}]
    put_table(client, entries_v1)
    leap1 = leap_gps(entries_v1, "2016-12-31")
    g = leap1 + 100  # 闰秒之后的读数
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": g, "water_level": 3.0},
    ]})
    d1 = client.post("/deliveries/2017-01-01").json()
    text_before = client.get("/deliveries/2017-01-01/csv").text

    # 换成只有更晚闰秒的表：该读数 offset 由 1 变 0，UTC 时刻变化
    put_table(client, [{"date": "2017-06-30", "offset": 1}])
    queued = [q["day"] for q in client.get("/redeliveries").json()["queue"]]
    assert "2017-01-01" in queued

    d2 = client.post("/deliveries/2017-01-01").json()
    assert d2["item_count"] == d1["item_count"]  # 读数没增减
    text_after = client.get("/deliveries/2017-01-01/csv").text
    assert text_after != text_before  # 但 UTC 时刻变了
    assert client.get("/redeliveries").json()["queue"] == []
