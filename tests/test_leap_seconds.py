"""闰秒表校验与 GPS->UTC 换算单元测试。"""

import pytest

from app.leap_seconds import (
    GPS_EPOCH,
    LeapEvent,
    LeapTable,
    LeapTableError,
    affected_gps_segments,
    segment_to_day_range,
)

# 真实 IERS 正闰秒历史（截至 2016-12-31 共 18 次）
REAL_LEAPS = [
    ("1981-06-30", 1), ("1982-06-30", 2), ("1983-06-30", 3), ("1985-06-30", 4),
    ("1987-12-31", 5), ("1989-12-31", 6), ("1990-12-31", 7), ("1992-06-30", 8),
    ("1993-06-30", 9), ("1994-06-30", 10), ("1995-12-31", 11), ("1997-06-30", 12),
    ("1998-12-31", 13), ("2005-12-31", 14), ("2008-12-31", 15), ("2012-06-30", 16),
    ("2015-06-30", 17), ("2016-12-31", 18),
]
REAL_ENTRIES = [{"date": d, "offset": o} for d, o in REAL_LEAPS]


def test_empty_table_gps_equals_utc():
    table = LeapTable.from_entries([])
    instant = table.gps_to_utc(0)
    assert instant.iso == "1980-01-06T00:00:00Z"
    assert table.format_utc(86400) == "1980-01-07T00:00:00Z"


def test_real_2016_leap_second_60_label_belongs_to_same_day():
    table = LeapTable.from_entries(REAL_ENTRIES)
    leap_gps = table.events[-1].leap_gps_second
    # 权威 GPS 秒：2016 闰秒点
    assert leap_gps == 1167264017
    assert table.format_utc(leap_gps) == "2016-12-31T23:59:60Z"
    # 23:59:60 归当天
    assert table.utc_day(leap_gps).isoformat() == "2016-12-31"
    # 前一秒、后一秒衔接正确
    assert table.format_utc(leap_gps - 1) == "2016-12-31T23:59:59Z"
    assert table.format_utc(leap_gps + 1) == "2017-01-01T00:00:00Z"
    assert table.format_utc(leap_gps + 2) == "2017-01-01T00:00:01Z"


def test_sparse_or_gapped_table_is_rejected():
    # 省略此前闰秒历史（首条 offset 不是 1）的表无法自洽换算闰秒前读数，
    # 必须退回，要求提交完整连续历史。
    with pytest.raises(LeapTableError):
        LeapTable.from_entries([{"date": "2016-12-31", "offset": 18}])
    with pytest.raises(LeapTableError):
        LeapTable.from_entries([
            {"date": "2016-12-31", "offset": 1},
            {"date": "2017-06-30", "offset": 3},  # 跳过 2
        ])


def test_full_history_agrees_with_authority_beyond_leap():
    # 完整历史表在闰秒点及其后的换算与权威 GPS-UTC 关系一致
    table = LeapTable.from_entries(REAL_ENTRIES)
    leap_gps = table.events[-1].leap_gps_second
    assert table.format_utc(leap_gps + 1) == "2017-01-01T00:00:00Z"
    assert table.format_utc(leap_gps + 2) == "2017-01-01T00:00:01Z"
    # 闰秒之后 GPS-UTC 恒为 18；从闰秒点起 86401 秒到 2017-01-02T00:00:00Z
    assert table.format_utc(leap_gps + 86401) == "2017-01-02T00:00:00Z"


def test_day_range_has_86401_seconds_and_round_trips():
    from datetime import date

    table = LeapTable.from_entries(REAL_ENTRIES)
    start, end = table.day_gps_range(date(2016, 12, 31))
    assert end - start == 86401
    leap_gps = table.events[-1].leap_gps_second
    assert start <= leap_gps < end
    # 完整历史表：区间内每个 GPS 秒都映射回当天
    days = {table.utc_day(g).isoformat() for g in range(start, end)}
    assert days == {"2016-12-31"}

    start2, end2 = table.day_gps_range(date(2016, 12, 30))
    assert end2 - start2 == 86400
    assert {table.utc_day(g).isoformat() for g in range(start2, end2)} == {"2016-12-30"}


def test_multiple_leaps_cumulative():
    table = LeapTable.from_entries([
        {"date": "1981-06-30", "offset": 1},
        {"date": "1982-06-30", "offset": 2},
    ])
    leap1 = table.events[0].leap_gps_second
    leap2 = table.events[1].leap_gps_second
    assert table.format_utc(leap1) == "1981-06-30T23:59:60Z"
    assert table.format_utc(leap2) == "1982-06-30T23:59:60Z"
    # 每个闰秒点前后衔接：59 -> 60 -> 次日 00:00
    assert table.format_utc(leap1 - 1) == "1981-06-30T23:59:59Z"
    assert table.format_utc(leap1 + 1) == "1981-07-01T00:00:00Z"
    assert table.format_utc(leap2 + 1) == "1982-07-01T00:00:00Z"
    # 第二次闰秒之后偏移为 2 持续生效（leap2+1 即次日 00:00:00）
    assert table.format_utc(leap2 + 2) == "1982-07-01T00:00:01Z"
    assert table.format_utc(leap2 + 3) == "1982-07-01T00:00:02Z"


@pytest.mark.parametrize(
    "bad",
    [
        [{"date": "2016-12-31", "offset": 0}],          # offset < 1
        [{"date": "2016-12-31", "offset": -1}],
        [
            {"date": "2016-12-31", "offset": 2},
            {"date": "2017-12-31", "offset": 2},        # offset 未递增
        ],
        [
            {"date": "2016-12-31", "offset": 5},
            {"date": "2017-12-31", "offset": 3},        # offset 倒退
        ],
        [
            {"date": "2017-12-31", "offset": 1},
            {"date": "2016-12-31", "offset": 2},        # 日期降序
        ],
        [
            {"date": "2016-12-31", "offset": 1},
            {"date": "2016-12-31", "offset": 2},        # 重复日期
        ],
        [{"date": "2016/12/31", "offset": 1}],          # 日期格式错
        [{"date": "not-a-date", "offset": 1}],
        [{"date": "2016-12-31"}],                       # 缺字段
        [{"date": "2016-12-31", "offset": 1, "x": 7}],  # 多余字段
        [{"date": "2016-12-31", "offset": "18"}],       # offset 非整数
        [{"date": 1231, "offset": 1}],                  # date 非字符串
        "not-a-list",
        {"date": "2016-12-31", "offset": 1},
    ],
)
def test_invalid_tables_rejected(bad):
    with pytest.raises(LeapTableError):
        LeapTable.from_entries(bad)


def test_contiguous_table_is_valid():
    # 完整连续历史（offset 从 1 逐条 +1）合法
    table = LeapTable.from_entries(REAL_ENTRIES)
    assert [e.offset for e in table.events] == list(range(1, 19))
    # 单闰秒世界（第一条即 offset=1）也是合法的完整历史
    single = LeapTable.from_entries([{"date": "2016-12-31", "offset": 1}])
    assert single.events[0].offset == 1


def _table(events: list[tuple[str, int]]) -> LeapTable:
    """直接构造内部表对象，绕过输入校验，专供受影响段纯函数测试。"""
    from datetime import date as _date

    return LeapTable(tuple(
        LeapEvent(day=_date.fromisoformat(d), offset=o) for d, o in events
    ))


def test_affected_segments_new_leap_covers_that_day_onward():
    old = LeapTable(())
    new = _table([("2016-12-31", 1)])
    segments = affected_gps_segments(old, new)
    leap_gps = new.events[0].leap_gps_second
    # 空表 -> 单闰秒表：:60 标签点与其后永久偏移差合并为一个开放区间
    assert segments == [(leap_gps, None)]
    start_day, end_day = segment_to_day_range(new, leap_gps, None)
    assert start_day.isoformat() == "2016-12-31"
    assert end_day is None


def test_affected_segments_same_position_different_offset_affects_afterward():
    # 闰秒日期相同但 offset 不同（1 -> 18）：闰秒点在两版表的 GPS 秒不同，
    # 从旧表闰秒点起标签即出现差异，并形成开放区间。
    old = _table([("2016-12-31", 1)])
    new = _table([("2016-12-31", 18)])
    segments = affected_gps_segments(old, new)
    assert len(segments) == 1
    lo, hi = segments[0]
    assert hi is None
    # 起点即旧表闰秒点（该秒在新表已按 offset=18 换算，标签不同）
    assert lo == old.events[0].leap_gps_second


def test_affected_segments_moved_leap_is_one_bounded_region():
    old = _table([("2016-12-31", 1)])
    new = _table([("2017-06-30", 1)])
    segments = affected_gps_segments(old, new)
    # 闰秒位置移动：旧点到新点之间偏移差 1，新区间有界
    assert len(segments) == 1
    lo, hi = segments[0]
    start_day, end_day = segment_to_day_range(new, lo, hi)
    assert start_day.isoformat() == "2017-01-01"
    assert end_day.isoformat() == "2017-06-30"
    # 新旧两个 :60 标签点都被该区间覆盖
    old_leap = old.events[0].leap_gps_second
    new_leap = new.events[0].leap_gps_second
    assert lo <= old_leap < hi and lo <= new_leap < hi
