"""水深校核纯逻辑：水位一致性判定、同秒取值与相邻秒线性插值。

本模块不碰数据库，只通过 :class:`LevelSource` 协议取数，便于单测与复用。

业务规则
--------
* 日档水位以**海图基准面为零**，复算水深 = 原水深 − 潮位。
* 优先取与测点**同 GPS 秒**的水位；没有同秒读数时，取测点前后最近的两个
  GPS 秒水位做线性插值。
* 所需秒在多份指定交付（日档交付号）中的水位**完全一致**才可使用，并保留
  各交付号；存在异值即判冲突，列出冲突交付号，**不跳过该秒**改取更远读数。
* 缺前（后）侧读数、任一端与测点间隔超过最大插值间隔，均不能复算。
* 无法核对的测点只给原因，不返回复算值。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


# ---- 数据结构 --------------------------------------------------------------


@dataclass(frozen=True)
class LevelReading:
    """一条交付明细中的水位读数。"""

    delivery_id: int
    gps_seconds: int
    water_level: float


@dataclass(frozen=True)
class LevelConsensus:
    """某个 GPS 秒在指定交付集合中的取值结论。

    * ``found=False``：指定交付中该秒没有任何读数。
    * ``found=True, ok=True``：各档水位完全一致，``level`` 即共识水位，
      ``readings`` 保留贡献该值的全部交付号。
    * ``found=True, ok=False``：存在异值（冲突），``readings`` 为全部异值读数。
    """

    found: bool
    ok: bool
    level: float | None
    readings: tuple[LevelReading, ...]


@dataclass(frozen=True)
class CheckPointInput:
    point_id: str
    gps_seconds: int
    original_depth: float
    reported_depth: float


@dataclass(frozen=True)
class CheckPointResult:
    """单点校核结论。``status="uncheckable"`` 时除原因外各计算字段为空。"""

    point_id: str
    gps_seconds: int
    reported_depth: float
    tolerance: float
    status: str  # "ok" | "uncheckable"
    method: str | None  # "exact" | "interpolated"
    tide_level: float | None
    recomputed_depth: float | None
    abs_diff: float | None
    within_tolerance: bool | None
    readings_used: tuple[dict, ...]
    interpolation: dict | None
    reason_code: str | None
    reason: str | None
    conflicting_delivery_ids: tuple[int, ...]

    def to_dict(self) -> dict:
        return {
            "point_id": self.point_id,
            "gps_seconds": self.gps_seconds,
            "status": self.status,
            "method": self.method,
            "tide_level": self.tide_level,
            "recomputed_depth": self.recomputed_depth,
            "reported_depth": self.reported_depth,
            "abs_diff": self.abs_diff,
            "within_tolerance": self.within_tolerance,
            "readings_used": list(self.readings_used),
            "interpolation": self.interpolation,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "conflicting_delivery_ids": list(self.conflicting_delivery_ids),
        }


class LevelSource(Protocol):
    """校核所需的最小取数接口，由持久层实现；每个方法只做点查，不扫全天明细。"""

    def readings_at(
        self, delivery_ids: list[int], gps_seconds: int
    ) -> list[LevelReading]: ...

    def nearest_before(
        self, delivery_ids: list[int], gps_seconds: int
    ) -> list[LevelReading]: ...

    def nearest_after(
        self, delivery_ids: list[int], gps_seconds: int
    ) -> list[LevelReading]: ...


# ---- 原因码 ----------------------------------------------------------------

REASON_CONFLICT = "conflict"
REASON_NO_NEIGHBOR = "no_neighbor"
REASON_SIDE_MISSING = "side_missing"
REASON_GAP_EXCEEDED = "gap_exceeded"


# ---- 纯逻辑 ----------------------------------------------------------------


def resolve_consensus(readings: list[LevelReading]) -> LevelConsensus:
    """判定同一 GPS 秒的多档读数是否一致。

    水位按存储数值**精确相等**判定（不做容差近似），保证异值可被如实暴露。
    """
    if not readings:
        return LevelConsensus(found=False, ok=False, level=None, readings=())
    distinct = {r.water_level for r in readings}
    if len(distinct) == 1:
        return LevelConsensus(
            found=True, ok=True, level=readings[0].water_level,
            readings=tuple(readings),
        )
    return LevelConsensus(found=True, ok=False, level=None, readings=tuple(readings))


def _reading_dict(reading: LevelReading, role: str) -> dict:
    return {
        "delivery_id": reading.delivery_id,
        "gps_seconds": reading.gps_seconds,
        "water_level": reading.water_level,
        "role": role,  # exact / before / after
    }


def _conflict_result(
    point: CheckPointInput,
    tolerance: float,
    consensus: LevelConsensus,
    gps_seconds: int,
) -> CheckPointResult:
    ids = sorted({r.delivery_id for r in consensus.readings})
    levels = sorted({r.water_level for r in consensus.readings})
    reason = (
        f"GPS 秒 {gps_seconds} 的水位在交付号 {ids} 中存在异值 "
        f"（分别为 {levels}），按规定不跳过该秒取更远读数，无法核对"
    )
    return CheckPointResult(
        point_id=point.point_id,
        gps_seconds=point.gps_seconds,
        reported_depth=point.reported_depth,
        tolerance=tolerance,
        status="uncheckable",
        method=None,
        tide_level=None,
        recomputed_depth=None,
        abs_diff=None,
        within_tolerance=None,
        readings_used=(),
        interpolation=None,
        reason_code=REASON_CONFLICT,
        reason=reason,
        conflicting_delivery_ids=tuple(ids),
    )


def _uncheckable(
    point: CheckPointInput,
    tolerance: float,
    reason_code: str,
    reason: str,
) -> CheckPointResult:
    return CheckPointResult(
        point_id=point.point_id,
        gps_seconds=point.gps_seconds,
        reported_depth=point.reported_depth,
        tolerance=tolerance,
        status="uncheckable",
        method=None,
        tide_level=None,
        recomputed_depth=None,
        abs_diff=None,
        within_tolerance=None,
        readings_used=(),
        interpolation=None,
        reason_code=reason_code,
        reason=reason,
        conflicting_delivery_ids=(),
    )


def verify_point(
    point: CheckPointInput,
    delivery_ids: list[int],
    max_gap_seconds: int,
    tolerance: float,
    source: LevelSource,
) -> CheckPointResult:
    """逐点校核：同秒优先，否则前后最近两秒线性插值。"""
    gps = point.gps_seconds

    # 1) 同秒读数优先
    exact = resolve_consensus(source.readings_at(delivery_ids, gps))
    if exact.found:
        if not exact.ok:
            return _conflict_result(point, tolerance, exact, gps)
        return _success(
            point, tolerance, method="exact", tide_level=exact.level,
            readings_used=tuple(
                _reading_dict(r, "exact") for r in exact.readings
            ),
            interpolation=None,
        )

    # 2) 没有同秒读数：取前后最近的两个 GPS 秒（各为一次点查，不向更远处找）
    before_rows = source.nearest_before(delivery_ids, gps)
    after_rows = source.nearest_after(delivery_ids, gps)
    before = resolve_consensus(before_rows)
    after = resolve_consensus(after_rows)

    # 所需秒有异值即冲突，不跳过该秒
    if before.found and not before.ok:
        return _conflict_result(
            point, tolerance, before, before_rows[0].gps_seconds
        )
    if after.found and not after.ok:
        return _conflict_result(
            point, tolerance, after, after_rows[0].gps_seconds
        )

    if not before.found and not after.found:
        return _uncheckable(
            point, tolerance, REASON_NO_NEIGHBOR,
            f"指定交付号 {delivery_ids} 中没有 GPS 秒 {gps} 的同秒读数，"
            "且其前后均无任何读数，无法插值核对",
        )
    if not before.found:
        return _uncheckable(
            point, tolerance, REASON_SIDE_MISSING,
            f"GPS 秒 {gps} 之前没有读数，缺少插值前端点，无法核对",
        )
    if not after.found:
        return _uncheckable(
            point, tolerance, REASON_SIDE_MISSING,
            f"GPS 秒 {gps} 之后没有读数，缺少插值后端点，无法核对",
        )

    # 3) 两端间隔均不得超限（缺一端或两端超限都不能复算）
    r_before = before.readings[0]
    r_after = after.readings[0]
    gap_before = gps - r_before.gps_seconds
    gap_after = r_after.gps_seconds - gps
    over = []
    if gap_before > max_gap_seconds:
        over.append(f"前间隔 {gap_before} 秒")
    if gap_after > max_gap_seconds:
        over.append(f"后间隔 {gap_after} 秒")
    if over:
        return _uncheckable(
            point, tolerance, REASON_GAP_EXCEEDED,
            f"插值间隔超过最大允许值 {max_gap_seconds} 秒"
            f"（{'、'.join(over)}），无法核对",
        )

    # 4) 线性插值：level = l0 + (l1-l0) * (g-g0)/(g1-g0)
    span = r_after.gps_seconds - r_before.gps_seconds  # 恒为正
    weight_after = (gps - r_before.gps_seconds) / span
    tide_level = r_before.water_level + (
        r_after.water_level - r_before.water_level
    ) * weight_after

    interpolation = {
        "before_gps_seconds": r_before.gps_seconds,
        "after_gps_seconds": r_after.gps_seconds,
        "before_gap_seconds": gap_before,
        "after_gap_seconds": gap_after,
        "weight_after": weight_after,
    }
    readings_used = tuple(
        [_reading_dict(r, "before") for r in before.readings]
        + [_reading_dict(r, "after") for r in after.readings]
    )
    return _success(
        point, tolerance, method="interpolated", tide_level=tide_level,
        readings_used=readings_used, interpolation=interpolation,
    )


def _success(
    point: CheckPointInput,
    tolerance: float,
    method: str,
    tide_level: float,
    readings_used: tuple[dict, ...],
    interpolation: dict | None,
) -> CheckPointResult:
    # 日档水位以海图基准面为零：复算水深 = 原水深 − 潮位
    recomputed = point.original_depth - tide_level
    diff = abs(recomputed - point.reported_depth)
    return CheckPointResult(
        point_id=point.point_id,
        gps_seconds=point.gps_seconds,
        reported_depth=point.reported_depth,
        tolerance=tolerance,
        status="ok",
        method=method,
        tide_level=tide_level,
        recomputed_depth=recomputed,
        abs_diff=diff,
        within_tolerance=diff <= tolerance,
        readings_used=readings_used,
        interpolation=interpolation,
        reason_code=None,
        reason=None,
        conflicting_delivery_ids=(),
    )
