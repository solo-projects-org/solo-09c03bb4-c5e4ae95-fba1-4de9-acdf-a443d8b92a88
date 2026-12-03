"""校核纯逻辑单测：用内存假 LevelSource，不碰数据库。"""

import pytest

from app.verification import (
    CheckPointInput,
    LevelReading,
    REASON_CONFLICT,
    REASON_GAP_EXCEEDED,
    REASON_NO_NEIGHBOR,
    REASON_SIDE_MISSING,
    resolve_consensus,
    verify_point,
)


def R(delivery_id: int, gps: int, level: float) -> LevelReading:
    return LevelReading(delivery_id, gps, level)


class FakeSource:
    """按秒索引的假数据源；每个方法模拟点查语义。"""

    def __init__(self, rows: list[LevelReading]):
        self.by_second: dict[int, list[LevelReading]] = {}
        for r in rows:
            self.by_second.setdefault(r.gps_seconds, []).append(r)

    def readings_at(self, delivery_ids, gps_seconds):
        wanted = set(delivery_ids)
        return [
            r for r in self.by_second.get(gps_seconds, []) if r.delivery_id in wanted
        ]

    def nearest_before(self, delivery_ids, gps_seconds):
        wanted = set(delivery_ids)
        secs = [g for g in self.by_second if g < gps_seconds
                if any(r.delivery_id in wanted for r in self.by_second[g])]
        return self.readings_at(delivery_ids, max(secs)) if secs else []

    def nearest_after(self, delivery_ids, gps_seconds):
        wanted = set(delivery_ids)
        secs = [g for g in self.by_second if g > gps_seconds
                if any(r.delivery_id in wanted for r in self.by_second[g])]
        return self.readings_at(delivery_ids, min(secs)) if secs else []


def point(gps=1000, original=12.0, reported=10.0, pid="P1"):
    return CheckPointInput(pid, gps, original, reported)


# ---- resolve_consensus ----------------------------------------------------


def test_consensus_empty():
    c = resolve_consensus([])
    assert c.found is False and c.ok is False and c.level is None


def test_consensus_same_level_across_deliveries():
    c = resolve_consensus([R(1, 100, 2.5), R(2, 100, 2.5), R(3, 100, 2.5)])
    assert c.found and c.ok and c.level == 2.5
    assert {r.delivery_id for r in c.readings} == {1, 2, 3}


def test_consensus_conflict_lists_distinct_levels():
    c = resolve_consensus([R(1, 100, 2.5), R(2, 100, 2.6)])
    assert c.found and not c.ok and c.level is None


def test_consensus_requires_exact_equality():
    # 不做容差近似：极小差异也算异值
    c = resolve_consensus([R(1, 100, 2.5), R(2, 100, 2.5000000001)])
    assert not c.ok


# ---- 同秒取值 --------------------------------------------------------------


def test_exact_reading_recomputes_depth_minus_tide():
    src = FakeSource([R(7, 1000, 2.0)])
    res = verify_point(point(original=12.0), [7], max_gap_seconds=60,
                       tolerance=0.1, source=src)
    assert res.status == "ok" and res.method == "exact"
    assert res.tide_level == 2.0
    assert res.recomputed_depth == 10.0  # 原水深 − 潮位
    assert res.abs_diff == 0.0 and res.within_tolerance is True
    assert res.readings_used[0]["delivery_id"] == 7
    assert res.readings_used[0]["role"] == "exact"
    assert res.interpolation is None


def test_exact_out_of_tolerance_boundary_is_inclusive():
    src = FakeSource([R(7, 1000, 2.0)])
    res = verify_point(point(original=12.0, reported=10.5), [7], 60, 0.5, src)
    assert res.abs_diff == 0.5 and res.within_tolerance is True
    res2 = verify_point(point(original=12.0, reported=10.51), [7], 60, 0.5, src)
    assert res2.within_tolerance is False


def test_exact_conflict_returns_conflicting_ids_and_no_fallback():
    src = FakeSource([R(1, 1000, 2.0), R(2, 1000, 3.0), R(3, 900, 1.0)])
    res = verify_point(point(), [1, 2, 3], 60, 0.1, src)
    assert res.status == "uncheckable"
    assert res.reason_code == REASON_CONFLICT
    assert res.conflicting_delivery_ids == (1, 2)
    assert res.recomputed_depth is None
    # 即使 900 秒有更远读数，也不跳过冲突秒去插值
    assert res.method is None and res.readings_used == ()


# ---- 线性插值 --------------------------------------------------------------


def test_interpolation_midpoint_and_weights():
    src = FakeSource([R(1, 940, 2.0), R(1, 1060, 5.0)])
    res = verify_point(point(gps=1000, original=15.0, reported=11.5),
                       [1], 120, 0.0, src)
    assert res.status == "ok" and res.method == "interpolated"
    assert res.tide_level == pytest.approx(3.5)  # 2 + (5-2)*60/120
    assert res.recomputed_depth == pytest.approx(11.5)
    assert res.interpolation == {
        "before_gps_seconds": 940,
        "after_gps_seconds": 1060,
        "before_gap_seconds": 60,
        "after_gap_seconds": 60,
        "weight_after": 0.5,
    }
    roles = [d["role"] for d in res.readings_used]
    assert roles == ["before", "after"]


def test_interpolation_non_uniform_weight():
    src = FakeSource([R(1, 100, 0.0), R(1, 200, 10.0)])
    res = verify_point(point(gps=125), [1], 100, 0.0, src)
    assert res.tide_level == pytest.approx(2.5)  # 权重 0.25
    assert res.interpolation["weight_after"] == pytest.approx(0.25)


def test_interpolation_uses_consensus_levels_and_keeps_all_delivery_ids():
    src = FakeSource([
        R(1, 900, 2.0), R(2, 900, 2.0),   # 前端点两档一致
        R(1, 1100, 4.0), R(2, 1100, 4.0), # 后端点两档一致
    ])
    res = verify_point(point(gps=1000), [1, 2], 200, 0.1, src)
    assert res.method == "interpolated" and res.tide_level == pytest.approx(3.0)
    used = {(d["gps_seconds"], d["delivery_id"]) for d in res.readings_used}
    assert used == {(900, 1), (900, 2), (1100, 1), (1100, 2)}


def test_interpolation_endpoint_conflict_does_not_skip_farther():
    src = FakeSource([
        R(1, 900, 2.0), R(2, 900, 2.9),   # 最近前端点冲突
        R(1, 800, 1.0),                   # 更远但可用的读数
        R(1, 1100, 4.0),
    ])
    res = verify_point(point(gps=1000), [1, 2], 500, 0.1, src)
    assert res.status == "uncheckable"
    assert res.reason_code == REASON_CONFLICT
    assert res.conflicting_delivery_ids == (1, 2)


def test_gap_exceeded_both_sides():
    src = FakeSource([R(1, 900, 2.0), R(1, 1100, 4.0)])
    res = verify_point(point(gps=1000), [1], 50, 0.1, src)
    assert res.status == "uncheckable"
    assert res.reason_code == REASON_GAP_EXCEEDED
    assert "100 秒" in res.reason and "50" in res.reason


def test_gap_exceeded_one_side_only():
    src = FakeSource([R(1, 990, 2.0), R(1, 1060, 4.0)])
    res = verify_point(point(gps=1000), [1], 30, 0.1, src)  # 前 10s 合规，后 60s 超限
    assert res.reason_code == REASON_GAP_EXCEEDED
    assert "后间隔 60 秒" in res.reason


def test_gap_equal_to_limit_is_allowed():
    src = FakeSource([R(1, 940, 2.0), R(1, 1060, 5.0)])
    res = verify_point(point(gps=1000), [1], 60, 0.1, src)  # 间隔恰为 60
    assert res.status == "ok"


def test_side_missing_before_and_after():
    src = FakeSource([R(1, 1100, 4.0)])
    res = verify_point(point(gps=1000), [1], 500, 0.1, src)
    assert res.reason_code == REASON_SIDE_MISSING and "之前" in res.reason

    src2 = FakeSource([R(1, 900, 2.0)])
    res2 = verify_point(point(gps=1000), [1], 500, 0.1, src2)
    assert res2.reason_code == REASON_SIDE_MISSING and "之后" in res2.reason


def test_no_neighbor_at_all():
    src = FakeSource([])
    res = verify_point(point(gps=1000), [1], 500, 0.1, src)
    # 指定交付里没有任何读数 -> 前后都没有，无法插值
    assert res.reason_code == REASON_NO_NEIGHBOR


def test_uncheckable_carries_no_computed_fields():
    src = FakeSource([R(1, 900, 2.0)])
    res = verify_point(point(gps=1000), [1], 500, 0.1, src)
    assert res.status == "uncheckable"
    assert res.tide_level is None and res.recomputed_depth is None
    assert res.abs_diff is None and res.within_tolerance is None
    d = res.to_dict()
    assert d["conflicting_delivery_ids"] == []
    assert d["readings_used"] == [] and d["interpolation"] is None
