"""端到端校核测试：同秒/插值/冲突/超限/跨日/交付钉版/请求校验/索引点查。"""

import pytest

ENTRIES = [{"date": "2016-12-31", "offset": 1}]
# 普通日：2017-01-02 的 00:00:00Z。2016 年末已发生 1 次闰秒（GPS-UTC=1），
# 该日 00:00:00Z 对应的 GPS 秒为 1167350401（由 day_gps_range 推出）。
G_BASE = 1167350401  # 2017-01-02T00:00:00Z


def setup_table_and_two_day_deliveries(client):
    """交付两个相邻 UTC 日，返回 (day1_delivery_id, day2_delivery_id)。"""
    client.put("/leap-table", json={"entries": ENTRIES})
    # 第一天 2017-01-02：00:00 与 01:00 两个读数
    day1 = [
        {"gps_seconds": G_BASE, "water_level": 2.0},
        {"gps_seconds": G_BASE + 3600, "water_level": 3.0},
    ]
    # 第二天 2017-01-03：00:00 与 01:00 两个读数
    day2 = [
        {"gps_seconds": G_BASE + 86400, "water_level": 4.0},
        {"gps_seconds": G_BASE + 86400 + 3600, "water_level": 5.0},
    ]
    r = client.post("/readings/import", json={"readings": day1 + day2})
    assert r.status_code == 200
    d1 = client.post("/deliveries/2017-01-02").json()["delivery_id"]
    d2 = client.post("/deliveries/2017-01-03").json()["delivery_id"]
    return d1, d2


def check(client, **overrides):
    payload = {
        "delivery_ids": [],
        "max_gap_seconds": 7200,
        "tolerance": 0.2,
        "points": [],
    }
    payload.update(overrides)
    return client.post("/depth-check", json=payload)


# ---- 同秒取值 --------------------------------------------------------------


def test_exact_second_depth_check_happy_path(client):
    d1, _ = setup_table_and_two_day_deliveries(client)
    r = check(client, delivery_ids=[d1], points=[
        {"point_id": "S1", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.0},
    ])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["delivery_ids_used"] == [d1]
    assert body["point_count"] == 1 and body["checked_count"] == 1
    item = body["results"][0]
    assert item["status"] == "ok" and item["method"] == "exact"
    assert item["tide_level"] == 2.0
    assert item["recomputed_depth"] == 10.0  # 12 - 2
    assert item["abs_diff"] == 0.0 and item["within_tolerance"] is True
    assert item["readings_used"] == [{
        "delivery_id": d1, "gps_seconds": G_BASE,
        "water_level": 2.0, "role": "exact",
    }]


def test_out_of_tolerance_flag_and_counts(client):
    d1, _ = setup_table_and_two_day_deliveries(client)
    r = check(client, delivery_ids=[d1], tolerance=0.3, points=[
        {"point_id": "S1", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.0},   # 差 0.0 合格
        {"point_id": "S2", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.5},   # 差 0.5 超差
    ])
    body = r.json()
    assert body["within_tolerance_count"] == 1
    assert body["out_of_tolerance_count"] == 1
    flags = {i["point_id"]: i["within_tolerance"] for i in body["results"]}
    assert flags == {"S1": True, "S2": False}


def test_multi_delivery_same_second_same_level_all_ids_kept(client):
    d1, _ = setup_table_and_two_day_deliveries(client)
    # 重交 2017-01-02 生成新交付号；读数未变，同秒水位一致
    d1b = client.post("/deliveries/2017-01-02").json()["delivery_id"]
    assert d1b != d1
    r = check(client, delivery_ids=[d1, d1b], points=[
        {"point_id": "S1", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.0},
    ])
    item = r.json()["results"][0]
    assert item["status"] == "ok"
    used_ids = sorted(x["delivery_id"] for x in item["readings_used"])
    assert used_ids == [d1, d1b]


def test_conflicting_levels_same_second_lists_ids_and_no_fallback(client):
    d1, d2 = setup_table_and_two_day_deliveries(client)
    # 改动读数水位后重交第一天：新档与旧档同秒异值
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": G_BASE, "water_level": 2.7},
    ]})
    d1b = client.post("/deliveries/2017-01-02").json()["delivery_id"]

    r = check(client, delivery_ids=[d1, d1b], max_gap_seconds=7200, points=[
        {"point_id": "S1", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.0},
    ])
    body = r.json()
    assert body["uncheckable_count"] == 1
    item = body["results"][0]
    assert item["status"] == "uncheckable"
    assert item["reason_code"] == "conflict"
    assert item["conflicting_delivery_ids"] == sorted([d1, d1b])
    assert item["recomputed_depth"] is None and item["readings_used"] == []
    # 不跳过该秒：即使 01:00 有读数也不会退化为插值
    assert item["method"] is None


# ---- 插值与跨日 ------------------------------------------------------------


def test_interpolation_within_same_delivery(client):
    d1, _ = setup_table_and_two_day_deliveries(client)
    g = G_BASE + 1800  # 00:00 与 01:00 正中
    r = check(client, delivery_ids=[d1], max_gap_seconds=3600, points=[
        {"point_id": "I1", "gps_seconds": g,
         "original_depth": 14.5, "reported_depth": 12.0},
    ])
    item = r.json()["results"][0]
    assert item["status"] == "ok" and item["method"] == "interpolated"
    assert item["tide_level"] == pytest.approx(2.5)
    assert item["recomputed_depth"] == pytest.approx(12.0)
    assert item["interpolation"]["before_gap_seconds"] == 1800
    assert item["interpolation"]["after_gap_seconds"] == 1800
    assert item["interpolation"]["weight_after"] == pytest.approx(0.5)
    assert [x["role"] for x in item["readings_used"]] == ["before", "after"]


def test_cross_day_interpolation_uses_two_deliveries(client):
    # 测点落在两天之间：前端点在第一天 01:00，后端点在次日 00:00
    d1, d2 = setup_table_and_two_day_deliveries(client)
    g_lo = G_BASE + 3600          # 第一天 01:00
    g_hi = G_BASE + 86400         # 次日 00:00
    g = (g_lo + g_hi) // 2        # 两端正中，间隔各 41400 秒
    r = check(client, delivery_ids=[d1, d2], max_gap_seconds=50000, points=[
        {"point_id": "X1", "gps_seconds": g,
         "original_depth": 13.0, "reported_depth": 9.0},
    ])
    item = r.json()["results"][0]
    assert item["status"] == "ok" and item["method"] == "interpolated"
    # 水位 3.0 与 4.0 的中点
    assert item["tide_level"] == pytest.approx(3.5)
    assert item["recomputed_depth"] == pytest.approx(9.5)
    pairs = {(x["gps_seconds"], x["delivery_id"], x["role"])
             for x in item["readings_used"]}
    assert pairs == {
        (g_lo, d1, "before"),
        (g_hi, d2, "after"),
    }
    assert item["interpolation"]["before_gap_seconds"] == 41400
    assert item["interpolation"]["after_gap_seconds"] == 41400


def test_gap_exceeded_and_side_missing(client):
    d1, d2 = setup_table_and_two_day_deliveries(client)
    # 间隔 1800 > 上限 600
    r = check(client, delivery_ids=[d1], max_gap_seconds=600, points=[
        {"point_id": "G1", "gps_seconds": G_BASE + 1800,
         "original_depth": 14.0, "reported_depth": 12.0},
    ])
    item = r.json()["results"][0]
    assert item["status"] == "uncheckable"
    assert item["reason_code"] == "gap_exceeded"
    assert "600" in item["reason"]

    # 只用第二天交付，却测第一天内的点 -> 前面没有读数
    r2 = check(client, delivery_ids=[d2], max_gap_seconds=100000, points=[
        {"point_id": "G2", "gps_seconds": G_BASE + 100,
         "original_depth": 14.0, "reported_depth": 12.0},
    ])
    item2 = r2.json()["results"][0]
    assert item2["status"] == "uncheckable"
    assert item2["reason_code"] == "side_missing"


def test_empty_delivery_has_no_readings(client):
    d1, _ = setup_table_and_two_day_deliveries(client)
    empty = client.post("/deliveries/2015-06-01").json()["delivery_id"]
    r = check(client, delivery_ids=[empty], points=[
        {"point_id": "E1", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.0},
    ])
    item = r.json()["results"][0]
    assert item["status"] == "uncheckable"
    assert item["reason_code"] == "no_neighbor"


# ---- 交付钉版与请求校验 ----------------------------------------------------


def test_redelivery_does_not_affect_pinned_delivery_id(client):
    d1, _ = setup_table_and_two_day_deliveries(client)
    # 后来重交日档，水位发生变化
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": G_BASE, "water_level": 9.9},
    ]})
    d1b = client.post("/deliveries/2017-01-02").json()["delivery_id"]

    # 指定旧交付号：仍读到旧水位 2.0，而不是现行读数 9.9
    r_old = check(client, delivery_ids=[d1], points=[
        {"point_id": "P", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.0},
    ])
    old = r_old.json()["results"][0]
    assert old["status"] == "ok" and old["tide_level"] == 2.0
    assert old["readings_used"][0]["delivery_id"] == d1

    # 指定新交付号：读到新水位 9.9
    r_new = check(client, delivery_ids=[d1b], points=[
        {"point_id": "P", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 2.1},
    ])
    new = r_new.json()["results"][0]
    assert new["tide_level"] == 9.9
    assert new["readings_used"][0]["delivery_id"] == d1b


def test_unknown_delivery_id_rejected(client):
    setup_table_and_two_day_deliveries(client)
    r = check(client, delivery_ids=[9999], points=[
        {"point_id": "P", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.0},
    ])
    assert r.status_code == 400
    assert "9999" in r.json()["detail"]


def test_duplicate_point_id_rejected(client):
    d1, _ = setup_table_and_two_day_deliveries(client)
    r = check(client, delivery_ids=[d1], points=[
        {"point_id": "P", "gps_seconds": G_BASE,
         "original_depth": 12.0, "reported_depth": 10.0},
        {"point_id": "P", "gps_seconds": G_BASE + 1,
         "original_depth": 12.0, "reported_depth": 10.0},
    ])
    assert r.status_code == 400 and "P" in r.json()["detail"]


def test_request_validation_errors(client):
    setup_table_and_two_day_deliveries(client)
    base_point = {"point_id": "P", "gps_seconds": G_BASE,
                  "original_depth": 12.0, "reported_depth": 10.0}
    # 空交付号 / 空测点 / 负间隔 / 负容差
    assert check(client, delivery_ids=[], points=[base_point]).status_code == 422
    assert check(client, delivery_ids=[1], points=[]).status_code == 422
    assert check(client, delivery_ids=[1], max_gap_seconds=0,
                 points=[base_point]).status_code == 422
    assert check(client, delivery_ids=[1], tolerance=-0.1,
                 points=[base_point]).status_code == 422
    # 非有限水深（直接发 JSON 文本，绕过 Python 客户端对 Infinity 的限制）
    r = client.post(
        "/depth-check",
        content=(
            '{"delivery_ids":[1],"max_gap_seconds":7200,"tolerance":0.2,'
            '"points":[{"point_id":"P","gps_seconds":'
            f'{G_BASE},"original_depth":Infinity,"reported_depth":10.0}}]}}'
        ),
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400


def test_queries_use_gps_index_not_full_scan(client):
    from app.main import db
    d1, d2 = setup_table_and_two_day_deliveries(client)

    # 新建的 GPS 秒单列索引已在库中
    indexes = {
        r[1] for r in db.conn.execute(
            "PRAGMA index_list(delivery_items)"
        ).fetchall()
    }
    assert "idx_delivery_items_gps" in indexes

    def plan_text(sql, args):
        rows = db.conn.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall()
        return " ".join(row[3] for row in rows)

    # 同秒点查：无论选哪个索引，都必须是索引查找而非全表扫描
    text = plan_text(
        "SELECT delivery_id, gps_seconds, water_level FROM delivery_items "
        "WHERE delivery_id IN (?) AND gps_seconds = ?",
        (d1, G_BASE),
    )
    assert "SCAN delivery_items" not in text
    assert "USING INDEX" in text.upper()

    # 仅按 GPS 秒过滤（跨任意交付集合的邻点查形态）：必须走 gps 单列索引
    text2 = plan_text(
        "SELECT MAX(gps_seconds) FROM delivery_items WHERE gps_seconds < ?",
        (G_BASE + 40000,),
    )
    assert "SCAN delivery_items" not in text2
    assert "idx_delivery_items_gps" in text2

    # 灌入一整天的秒级明细（86400 行）模拟真实日档：多交付号邻点查不扫全天
    bulk = [
        {"gps_seconds": G_BASE + 86400 + i, "water_level": 1.0 + i * 1e-6}
        for i in range(2000)
    ]
    client.post("/readings/import", json={"readings": bulk})
    d_big = client.post("/deliveries/2017-01-04").json()["delivery_id"]
    text3 = plan_text(
        "SELECT MIN(gps_seconds) FROM delivery_items "
        "WHERE delivery_id IN (?, ?) AND gps_seconds > ?",
        (d1, d_big, G_BASE + 86400 + 1000),
    )
    assert "SCAN delivery_items" not in text3  # 抽查短测线不逐条扫描整天明细


def test_csv_of_redelivered_day_remains_immutable_history(client):
    # 旧明细在重交后仍可按旧交付号读到（钉版校核的数据基础）
    from app.main import db
    d1, _ = setup_table_and_two_day_deliveries(client)
    client.post("/readings/import", json={"readings": [
        {"gps_seconds": G_BASE, "water_level": 9.9},
    ]})
    client.post("/deliveries/2017-01-02")
    old_items = db.conn.execute(
        "SELECT gps_seconds, water_level FROM delivery_items "
        "WHERE delivery_id=? ORDER BY row_order", (d1,)
    ).fetchall()
    assert dict(old_items[0])["water_level"] == 2.0
