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


# ---- 补交队列 -------------------------------------------------------------

@app.get("/redeliveries")
def list_redeliveries() -> dict:
    return {"queue": db.list_redeliveries()}
