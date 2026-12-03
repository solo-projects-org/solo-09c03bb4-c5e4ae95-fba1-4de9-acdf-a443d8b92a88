"""FastAPI 应用：闰秒表管理、读数导入、按 UTC 日交付 CSV 与补交队列。"""

from __future__ import annotations

import json
import math
import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from .db import Database
from .leap_seconds import LeapTableError

DB_PATH = os.environ.get("TIDES_DB_PATH", "/data/tides.db")
CSV_DIR = os.environ.get("TIDES_CSV_DIR", "/data/csv")

app = FastAPI(
    title="水文库验潮日档补交服务",
    version="1.0.0",
    description=(
        "导入验潮仪读数（GPS 秒 + 水位），按 UTC 日交付 CSV；"
        "支持正闰秒表整表更正、23:59:60 归当天与按补交清单重取。"
    ),
)
db = Database(DB_PATH, CSV_DIR)


# ---- 请求模型 -------------------------------------------------------------

class ReadingIn(BaseModel):
    gps_seconds: int = Field(..., ge=0, description="自 GPS 纪元 1980-01-06 起的连续秒数")
    water_level: float


class ReadingBatch(BaseModel):
    readings: list[ReadingIn] = Field(..., min_length=1)


class LeapTableIn(BaseModel):
    entries: list[dict]


class VerifyPointIn(BaseModel):
    point_id: str = Field(..., min_length=1, description="测点编号")
    gps_seconds: int = Field(..., ge=0, description="测点 GPS 秒")
    original_depth: float = Field(..., description="原水深（测深成果）")
    reported_depth: float = Field(..., description="报送水深")


class DepthCheckRequest(BaseModel):
    delivery_ids: list[int] = Field(..., min_length=1, description="指定的日档交付号，只读取这些交付")
    max_gap_seconds: int = Field(..., ge=1, description="允许的最大插值间隔（秒），任一端超限即不能复算")
    tolerance: float = Field(..., ge=0, description="允许的水深误差，按复算与报送的绝对差判定")
    points: list[VerifyPointIn] = Field(..., min_length=1)


# ---- 健康检查 -------------------------------------------------------------

@app.get("/health")
def health() -> dict:
    row = db.active_table_row()
    return {
        "status": "ok",
        "active_leap_table_version": row["version"] if row else None,
    }


# ---- 闰秒表 ---------------------------------------------------------------

@app.get("/leap-table/active")
def get_active_leap_table() -> dict:
    row = db.active_table_row()
    if row is None:
        return {"active": False, "version": None, "entries": []}
    return {
        "active": True,
        "version": row["version"],
        "table_id": row["id"],
        "created_at": row["created_at"],
        "entries": json.loads(row["entries_json"]),
    }


@app.put("/leap-table")
def put_leap_table(payload: LeapTableIn) -> dict:
    """整表更正。无效表返回 400 且沿用原表（原表一行不动）。"""
    try:
        result = db.replace_leap_table(payload.entries)
    except LeapTableError as exc:
        raise HTTPException(status_code=400, detail=f"无效闰秒表，已退回并沿用原表：{exc}")
    return {"ok": True, **result}


# ---- 读数 -----------------------------------------------------------------

@app.post("/readings/import")
def import_readings(payload: ReadingBatch) -> dict:
    batch: list[dict] = []
    for r in payload.readings:
        if not math.isfinite(r.water_level):
            raise HTTPException(status_code=400, detail="water_level 必须是有限数值")
        batch.append({"gps_seconds": r.gps_seconds, "water_level": r.water_level})
    return db.import_readings(batch)


@app.get("/readings")
def get_readings(limit: int = 500) -> dict:
    return {"readings": db.list_readings(limit)}


# ---- 日档交付 -------------------------------------------------------------

@app.post("/deliveries/{day}")
def create_delivery(day: str) -> dict:
    """按现行表重取该 UTC 日并交付；当天没有读数则交付仅含表头的空表。"""
    try:
        result = db.deliver_day(day)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, **result}


@app.get("/deliveries")
def list_deliveries() -> dict:
    return {"deliveries": db.list_deliveries()}


@app.get("/deliveries/{day}")
def get_latest_delivery(day: str) -> dict:
    view = db.latest_delivery_view(day)
    if view is None:
        raise HTTPException(status_code=404, detail=f"{day} 尚无交付记录")
    return view


@app.get("/deliveries/{day}/csv", response_class=PlainTextResponse)
def get_latest_csv(day: str) -> str:
    text = db.read_latest_csv(day)
    if text is None:
        raise HTTPException(status_code=404, detail=f"{day} 尚无交付记录")
    return text


# ---- 水深校核 -------------------------------------------------------------

@app.post("/depth-check")
def check_depths(payload: DepthCheckRequest) -> dict:
    """用指定日档交付号核对报送水深：同秒优先，否则前后最近两秒线性插值。

    只读取请求列出的交付号——即使同一日档后来重交产生新版本，也不会被采用。
    无法核对的测点只给原因（冲突/缺端/间隔超限等），不返回复算值。
    """
    point_ids = [p.point_id for p in payload.points]
    dupes = sorted({pid for pid in point_ids if point_ids.count(pid) > 1})
    if dupes:
        raise HTTPException(
            status_code=400,
            detail=f"测点编号不得重复：{dupes}",
        )
    for p in payload.points:
        if not math.isfinite(p.original_depth) or not math.isfinite(p.reported_depth):
            raise HTTPException(status_code=400, detail="水深必须是有限数值")

    requested = sorted(set(payload.delivery_ids))
    existing = db.existing_delivery_ids(requested)
    missing = [i for i in requested if i not in existing]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"以下日档交付号不存在：{missing}，请先交付后再校核",
        )

    results = db.verify_depths(
        delivery_ids=requested,
        max_gap_seconds=payload.max_gap_seconds,
        tolerance=payload.tolerance,
        points=[p.model_dump() for p in payload.points],
    )
    items = [r.to_dict() for r in results]
    checked = [i for i in items if i["status"] == "ok"]
    return {
        "ok": True,
        "delivery_ids_used": requested,
        "max_gap_seconds": payload.max_gap_seconds,
        "tolerance": payload.tolerance,
        "point_count": len(items),
        "checked_count": len(checked),
        "uncheckable_count": len(items) - len(checked),
        "within_tolerance_count": sum(1 for i in checked if i["within_tolerance"]),
        "out_of_tolerance_count": sum(
            1 for i in checked if not i["within_tolerance"]
        ),
        "results": items,
    }


# ---- 补交队列 -------------------------------------------------------------

@app.get("/redeliveries")
def list_redeliveries() -> dict:
    return {"queue": db.list_redeliveries()}
