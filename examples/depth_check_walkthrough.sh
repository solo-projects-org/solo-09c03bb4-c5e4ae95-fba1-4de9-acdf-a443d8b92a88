#!/usr/bin/env bash
# 水深校核端到端示例：跨 UTC 日插值、同秒核对、冲突/超限/钉版。
# 用法：先 `docker compose up -d --build`，再运行本脚本（需要 curl 与 jq）。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"

echo "== 0. 健康检查 =="
curl -sS "$BASE/health" | jq .

echo "== 1. 装入闰秒表（单闰秒：2016-12-31，其后 GPS-UTC=1 秒）=="
curl -sS -X PUT "$BASE/leap-table" \
  -H 'Content-Type: application/json' \
  -d '{"entries":[{"date":"2016-12-31","offset":1}]}' | jq .version

echo "== 2. 导入两个相邻 UTC 日的验潮读数并交付，记下两个交付号 =="
# 1167350401 = 2017-01-02T00:00:00Z，1167354001 = 同日 01:00:00Z
curl -sS -X POST "$BASE/readings/import" \
  -H 'Content-Type: application/json' \
  -d '{"readings":[
    {"gps_seconds":1167350401,"water_level":2.00},
    {"gps_seconds":1167354001,"water_level":3.00}
  ]}' | jq .inserted
# 1167436801 = 2017-01-03T00:00:00Z，1167440401 = 同日 01:00:00Z
curl -sS -X POST "$BASE/readings/import" \
  -H 'Content-Type: application/json' \
  -d '{"readings":[
    {"gps_seconds":1167436801,"water_level":4.00},
    {"gps_seconds":1167440401,"water_level":5.00}
  ]}' | jq .inserted

D1=$(curl -sS -X POST "$BASE/deliveries/2017-01-02" | jq .delivery_id)
D2=$(curl -sS -X POST "$BASE/deliveries/2017-01-03" | jq .delivery_id)
echo "交付号：2017-01-02 -> $D1，2017-01-03 -> $D2"

echo "== 3. 跨日校核：测点 1167395401 落在两天之间，两端间隔各 41400 秒 =="
# 前端点 1167354001 水位 3.00（第一天 01:00），后端点 1167436801 水位 4.00（次日 00:00）
# 中点线性插值潮位 = 3.50；复算水深 = 原水深 13.50 − 3.50 = 10.00
curl -sS -X POST "$BASE/depth-check" \
  -H 'Content-Type: application/json' \
  -d "{
    \"delivery_ids\": [$D1, $D2],
    \"max_gap_seconds\": 50000,
    \"tolerance\": 0.30,
    \"points\": [
      {\"point_id\": \"CROSS-01\", \"gps_seconds\": 1167395401,
       \"original_depth\": 13.50, \"reported_depth\": 10.00}
    ]
  }" | jq .

echo "== 4. 同秒核对（优先取同秒，不插值）：2017-01-02T00:00 水位 2.00 =="
# 复算水深 = 12.00 − 2.00 = 10.00；EXACT-01 差 0.20 在 0.30 容差内，EXACT-02 超差
curl -sS -X POST "$BASE/depth-check" \
  -H 'Content-Type: application/json' \
  -d "{
    \"delivery_ids\": [$D1],
    \"max_gap_seconds\": 3600,
    \"tolerance\": 0.30,
    \"points\": [
      {\"point_id\": \"EXACT-01\", \"gps_seconds\": 1167350401,
       \"original_depth\": 12.00, \"reported_depth\": 10.20},
      {\"point_id\": \"EXACT-02\", \"gps_seconds\": 1167350401,
       \"original_depth\": 12.00, \"reported_depth\": 11.00}
    ]
  }" | jq '.results[] | {point_id, method, tide_level, recomputed_depth, abs_diff, within_tolerance}'

echo "== 5. 无法核对的点只说明原因：间隔超限 / 缺前端点 =="
# GAP-01：前后读数各距 1800 秒，超过最大插值间隔 600 秒
curl -sS -X POST "$BASE/depth-check" \
  -H 'Content-Type: application/json' \
  -d "{
    \"delivery_ids\": [$D1, $D2],
    \"max_gap_seconds\": 600,
    \"tolerance\": 0.30,
    \"points\": [
      {\"point_id\": \"GAP-01\", \"gps_seconds\": 1167352201,
       \"original_depth\": 14.00, \"reported_depth\": 12.00}
    ]
  }" | jq '.results[] | {point_id, status, reason_code, reason}'
# SIDE-01：只给次日交付号，却核对第一天内的点（1167350500 < 次日首个读数），前面没有读数
curl -sS -X POST "$BASE/depth-check" \
  -H 'Content-Type: application/json' \
  -d "{
    \"delivery_ids\": [$D2],
    \"max_gap_seconds\": 50000,
    \"tolerance\": 0.30,
    \"points\": [
      {\"point_id\": \"SIDE-01\", \"gps_seconds\": 1167350500,
       \"original_depth\": 14.00, \"reported_depth\": 12.00}
    ]
  }" | jq '.results[] | {point_id, status, reason_code, reason}'

echo "== 6. 异值冲突：重交第一天后，新旧交付号同秒水位不一致 =="
curl -sS -X POST "$BASE/readings/import" \
  -H 'Content-Type: application/json' \
  -d '{"readings":[{"gps_seconds":1167350401,"water_level":2.70}]}' | jq .updated
D1_NEW=$(curl -sS -X POST "$BASE/deliveries/2017-01-02" | jq .delivery_id)
echo "重交后的新交付号：$D1_NEW（旧交付号 $D1 仍保留）"
curl -sS -X POST "$BASE/depth-check" \
  -H 'Content-Type: application/json' \
  -d "{
    \"delivery_ids\": [$D1, $D1_NEW],
    \"max_gap_seconds\": 3600,
    \"tolerance\": 0.30,
    \"points\": [
      {\"point_id\": \"CONFLICT-01\", \"gps_seconds\": 1167350401,
       \"original_depth\": 12.00, \"reported_depth\": 10.00}
    ]
  }" | jq '.results[]'

echo "== 7. 钉版：仍指定旧交付号 $D1 时，读到的是旧水位 2.00 而非 2.70 =="
curl -sS -X POST "$BASE/depth-check" \
  -H 'Content-Type: application/json' \
  -d "{
    \"delivery_ids\": [$D1],
    \"max_gap_seconds\": 3600,
    \"tolerance\": 0.30,
    \"points\": [
      {\"point_id\": \"PINNED-01\", \"gps_seconds\": 1167350401,
       \"original_depth\": 12.00, \"reported_depth\": 10.00}
    ]
  }" | jq '.results[] | {point_id, tide_level, readings_used}'
