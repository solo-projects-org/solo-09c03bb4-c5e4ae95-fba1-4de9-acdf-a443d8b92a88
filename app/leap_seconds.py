"""正闰秒表与 GPS 秒 -> UTC 时刻换算（纯逻辑，无 I/O，便于测试）。

数据模型
--------
一版闰秒表是一个有序条目列表，每个条目::

    {"date": "YYYY-MM-DD", "offset": N}

表示该 UTC 日插入一个正闰秒，闰秒之后 GPS - UTC = N 秒。
本系统只接受正闰秒表，且要求提交**完整连续的闰秒历史**：日期严格升序，
offset 从 1 开始逐条 +1（第 i 条的 offset 必须为 i）。这样闰秒点的 GPS
位置与其前后偏移才能自洽，保证每个读数都能被唯一地归入某个 UTC 日。

关键事实
--------
* GPS 纪元：1980-01-06T00:00:00Z，GPS 时间连续、不含闰秒。
* 设闰秒日为纪元后第 d 天、此前已有 k 个正闰秒，则 UTC 23:59:60
  对应的 GPS 秒为 ``leap_gps = (d+1)*86400 + k``（见 LeapEvent 的推导）。
* GPS 秒恰好等于 leap_gps 时，UTC 标签固定为当天 23:59:60，归当天。
* 普通秒的偏移 = 严格小于该 GPS 秒的闰秒点个数（闰秒点不占普通秒序号）。
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

GPS_EPOCH = date(1980, 1, 6)
SECONDS_PER_DAY = 86400
LEAP_LABEL = "23:59:60"


class LeapTableError(ValueError):
    """闰秒表结构或内容无效。"""


@dataclass(frozen=True)
class UtcInstant:
    """UTC 时刻标签。

    Python 原生 datetime 不允许 second=60，闰秒点用 ``is_leap=True``
    且 ``label`` 为 ``23:59:60`` 显式表达；日期即闰秒当天。
    """

    day: date
    label: str  # HH:MM:SS，允许 23:59:60
    is_leap: bool

    @property
    def iso(self) -> str:
        return f"{self.day.isoformat()}T{self.label}Z"

    def as_datetime(self) -> datetime:
        """非闰秒时刻可安全转原生 datetime；闰秒点调用会报错。"""
        if self.is_leap:
            raise ValueError("23:59:60 无法用原生 datetime 表示")
        return datetime.combine(
            self.day,
            datetime.strptime(self.label, "%H:%M:%S").time(),
            tzinfo=timezone.utc,
        )


@dataclass(frozen=True)
class LeapEvent:
    day: date
    offset: int  # 该闰秒之后 GPS-UTC 的累计秒数

    @property
    def leap_gps_second(self) -> int:
        """UTC 23:59:60 这一秒对应的 GPS 秒计数。

        设闰秒日为纪元后第 d 天、闰秒后累计偏移为 N（即本条 offset）。
        次日 00:00:00 的 GPS 秒为 ``(d+1)*86400 + N``（UTC 流逝秒数加
        累计闰秒），闰秒点比它早 1 秒::

            leap_gps = (d+1)*86400 + N - 1

        例：2016-12-31、offset=18 -> 1167264017（与 IERS 权威值一致），
        其下一秒 1167264018 即 2017-01-01T00:00:00Z。
        公式只依赖 offset 数值，因此稀疏表（只给当前生效条目）在该闰秒
        时刻及其后的换算依然准确。
        """
        days = (self.day - GPS_EPOCH).days
        return (days + 1) * SECONDS_PER_DAY + self.offset - 1

    def to_entry(self) -> dict:
        return {"date": self.day.isoformat(), "offset": self.offset}


@dataclass(frozen=True)
class LeapTable:
    events: tuple[LeapEvent, ...]

    @classmethod
    def from_entries(cls, raw: object) -> "LeapTable":
        return cls(validate_entries(raw))

    def to_entries(self) -> list[dict]:
        return [e.to_entry() for e in self.events]

    # ---- 换算 ----------------------------------------------------------

    def _leap_gps_array(self) -> list[int]:
        return [e.leap_gps_second for e in self.events]

    def gps_to_utc(self, gps_seconds: int) -> UtcInstant:
        """把 GPS 秒换算成 UTC 时刻标签。

        闰秒日的 23:59:60 用 ``is_leap=True`` 的 UtcInstant 表示，
        日期即闰秒当天。对普通秒，生效偏移取“最近一个严格小于当前 GPS 秒
        的闰秒点”的 offset（之前无闰秒则为 0）；闰秒点本身单独识别。
        """
        leap_gps = self._leap_gps_array()
        i = bisect_left(leap_gps, gps_seconds)

        if i < len(self.events) and leap_gps[i] == gps_seconds:
            return UtcInstant(day=self.events[i].day, label=LEAP_LABEL, is_leap=True)

        # 普通秒：最近一个已越过的闰秒点的累计 offset 生效
        offset = self.events[i - 1].offset if i > 0 else 0
        elapsed = gps_seconds - offset
        day_idx, rem = divmod(elapsed, SECONDS_PER_DAY)
        hh, rest = divmod(rem, 3600)
        mm, ss = divmod(rest, 60)
        return UtcInstant(
            day=GPS_EPOCH + timedelta(days=day_idx),
            label=f"{hh:02d}:{mm:02d}:{ss:02d}",
            is_leap=False,
        )

    def utc_day(self, gps_seconds: int) -> date:
        """GPS 秒所属的 UTC 日（23:59:60 归当天）。"""
        return self.gps_to_utc(gps_seconds).day

    def day_gps_range(self, day: date) -> tuple[int, int]:
        """某 UTC 日覆盖的 GPS 秒半开区间 ``[start, end)``。

        以当天之前最近闰秒的累计偏移 k（无则 0）为基准：当天 00:00:00 的
        GPS 秒为 ``d*86400 + k``。若当天含闰秒（闰秒后偏移 N），区间延伸到
        次日 00:00:00 的 GPS 秒 ``(d+1)*86400 + N``，比普通日多容纳闰秒。
        完整历史表中 N=k+1，闰秒日恰为 86401 个 GPS 秒。
        """
        day_idx = (day - GPS_EPOCH).days
        before = [e for e in self.events if e.day < day]
        on_day = [e for e in self.events if e.day == day]
        offset_before = before[-1].offset if before else 0
        start = day_idx * SECONDS_PER_DAY + offset_before
        if on_day:
            end = (day_idx + 1) * SECONDS_PER_DAY + on_day[0].offset
        else:
            end = (day_idx + 1) * SECONDS_PER_DAY + offset_before
        return start, end

    def format_utc(self, gps_seconds: int) -> str:
        """ISO8601 字符串，保留 23:59:60。"""
        return self.gps_to_utc(gps_seconds).iso


# ---- 校验 ----------------------------------------------------------------

def _parse_day(value: object) -> date:
    if not isinstance(value, str):
        raise LeapTableError(f"date 必须是 YYYY-MM-DD 字符串，收到 {value!r}")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise LeapTableError(f"非法日期 {value!r}，应为 YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise LeapTableError(f"非法日期 {value!r}，应为 YYYY-MM-DD（无前导零缺失）")
    return parsed


def validate_entries(raw: object) -> tuple[LeapEvent, ...]:
    """校验外部提交的闰秒表，返回不可变事件元组；无效则抛 LeapTableError。"""
    if not isinstance(raw, list):
        raise LeapTableError("闰秒表必须是条目列表")

    raw_events: list[tuple[date, int]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise LeapTableError(f"第 {idx} 条不是对象")
        if set(item.keys()) != {"date", "offset"}:
            raise LeapTableError(
                f"第 {idx} 条只能包含 date 和 offset 两个字段，收到 {sorted(item.keys())}"
            )
        offset = item["offset"]
        if isinstance(offset, bool) or not isinstance(offset, int):
            raise LeapTableError(f"第 {idx} 条 offset 必须是整数，收到 {offset!r}")
        if offset < 1:
            raise LeapTableError(f"第 {idx} 条 offset 必须 >= 1（只支持正闰秒）")
        raw_events.append((_parse_day(item["date"]), offset))

    if not raw_events:
        return tuple()  # 空表合法：GPS 与 UTC 无差

    prev_day: date | None = None
    for idx, (day, offset) in enumerate(raw_events, start=1):
        if prev_day is not None and day <= prev_day:
            raise LeapTableError("闰秒日期必须严格升序且不重复")
        if offset != idx:
            raise LeapTableError(
                f"第 {idx} 条（{day.isoformat()}）的 offset 必须为 {idx}："
                f"正闰秒表需提交完整连续历史，offset 从 1 开始逐条 +1，"
                f"不能省略此前的闰秒（收到 {offset}）"
            )
        prev_day = day

    return tuple(
        LeapEvent(day=day, offset=offset)
        for day, offset in raw_events
    )


# ---- 换表影响面 -----------------------------------------------------------

def affected_gps_segments(old: LeapTable, new: LeapTable) -> list[tuple[int, int | None]]:
    """两版表对 GPS->UTC 映射不同的 GPS 半开区间列表（无需扫描任何读数）。

    把两版闰秒点（leap_gps）归并为切点，逐段比较普通秒偏移（该秒之前
    的闰秒事件数），并单独比较每个闰秒点的 :60 标签；任一处不同即受影响。
    返回 ``[(start, end_or_None), ...]``，end=None 表示延伸到无穷远。
    """
    old_bounds = [e.leap_gps_second for e in old.events]
    new_bounds = [e.leap_gps_second for e in new.events]
    bounds = sorted(set(old_bounds) | set(new_bounds))

    def normal_offset(table: LeapTable, gps: int) -> int:
        """普通秒生效偏移 = 最近一个严格小于该 GPS 秒的闰秒点 offset（无则 0）。"""
        bounds = [e.leap_gps_second for e in table.events]
        i = bisect_left(bounds, gps)
        return table.events[i - 1].offset if i > 0 else 0

    # 1) 普通秒区间：切点把 GPS 轴切成段，每段内偏移恒定
    cuts = [0] + [b + 1 for b in bounds] + [None]
    segments: list[tuple[int, int | None]] = []
    for lo, hi in zip(cuts, cuts[1:]):
        if normal_offset(old, lo) != normal_offset(new, lo):
            segments.append((lo, hi))

    # 2) 闰秒点本身（:60 标签），逐点比较
    for g in bounds:
        if old.format_utc(g) != new.format_utc(g):
            point_seg = (g, g + 1)
            if not any(lo <= g and (hi is None or g < hi) for lo, hi in segments):
                segments.append(point_seg)

    # 合并相邻段，保持有序
    segments.sort()
    merged: list[tuple[int, int | None]] = []
    for lo, hi in segments:
        if merged and merged[-1][1] == lo:
            merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def segment_to_day_range(table: LeapTable, lo: int, hi: int | None) -> tuple[date, date | None]:
    """把受影响 GPS 段换算成 UTC 日闭区间，右端 None 表示开放。"""
    start_day = table.utc_day(lo)
    end_day = None if hi is None else table.utc_day(hi - 1)
    return start_day, end_day


def segment_day_span(
    old: LeapTable, new: LeapTable, lo: int, hi: int | None
) -> tuple[date, date | None]:
    """受影响段在“新旧两版表”下覆盖的 UTC 日并集。

    段边界处同一个 GPS 秒在两版表可能落到不同 UTC 日（如旧表 23:59:60、
    新表次日 00:00:00），只按一版换算会漏掉另一版的已交付日档。
    """
    start_candidates = [old.utc_day(lo), new.utc_day(lo)]
    if hi is None:
        return min(start_candidates), None
    end_candidates = [old.utc_day(hi - 1), new.utc_day(hi - 1)]
    return min(start_candidates), max(end_candidates)
