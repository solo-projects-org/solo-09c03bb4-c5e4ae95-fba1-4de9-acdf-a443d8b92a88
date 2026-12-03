#!/usr/bin/env bash
# 端到端 API 演示：跨闰秒取档 + 闰秒表更正后的补交。
# 用法：先 `docker compose up -d`，再运行本脚本（需要 curl 与 jq）。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
here="$(cd "$(dirname "$0")" && pwd)"

echo "== 0. 健康检查 =="
curl -sS "$BASE/health" | jq .

echo "== 1. 装入现行正闰秒日期表（IERS 截至 2016，共 18 次）=="
curl -sS -X PUT "$BASE/leap-table" \
  -H 'Content-Type: application/json' \
  -d "{\"entries\": $(cat "$here/leap_table_iers_2016.json")}" | jq .

echo "== 2. 导入跨 2016 闰秒的三条读数（原始 GPS 秒 + 水位）=="
# 1167264016 = 2016-12-31T23:59:59Z
# 1167264017 = 2016-12-31T23:59:60Z  （闰秒，归当天）
# 1167264018 = 2017-01-01T00:00:00Z
curl -sS -X POST "$BASE/readings/import" \
  -H 'Content-Type: application/json' \
  -d '{"readings":[
    {"gps_seconds":1167264016,"water_level":2.10},
    {"gps_seconds":1167264017,"water_level":2.20},
    {"gps_seconds":1167264018,"water_level":2.30}
  ]}' | jq .

echo "== 3. 交付 2016-12-31 日档（应含 59 与 60 两条，60 归当天）=="
curl -sS -X POST "$BASE/deliveries/2016-12-31" | jq .
echo "--- CSV 内容 ---"
curl -sS "$BASE/deliveries/2016-12-31/csv"

echo "== 4. 交付次日档（只含 00:00:00 一条）=="
curl -sS -X POST "$BASE/deliveries/2017-01-01" | jq .
curl -sS "$BASE/deliveries/2017-01-01/csv"

echo "== 5. 重取一个当天没有读数的日子 -> 仅表头的空表 =="
curl -sS -X POST "$BASE/deliveries/2015-06-01" | jq .
curl -sS "$BASE/deliveries/2015-06-01/csv"

echo "== 6. 无效闰秒表被退回（400），原表沿用 =="
curl -sS -o /dev/null -w "HTTP %{http_code}\n" -X PUT "$BASE/leap-table" \
  -H 'Content-Type: application/json' \
  -d '{"entries":[{"date":"2016-12-31","offset":0}]}'
curl -sS "$BASE/leap-table/active" | jq '.version, .entries | length'

echo "== 7. 整表更正：把最后一次闰秒从 2016-12-31 改到 2017-06-30 =="
curl -sS -X PUT "$BASE/leap-table" \
  -H 'Content-Type: application/json' \
  -d "{\"entries\": $(cat "$here/leap_table_corrected_2017.json")}" | jq .

echo "== 8. 查看补交清单（只列受影响的已交付日；2015-06-01 不在内）=="
curl -sS "$BASE/redeliveries" | jq .

echo "== 9. 按现行表重取补交 2016-12-31（原 :60 读数已移到次日）并销项 =="
curl -sS -X POST "$BASE/deliveries/2016-12-31" | jq .
curl -sS "$BASE/deliveries/2016-12-31/csv"
curl -sS "$BASE/redeliveries" | jq .

echo "== 10. 重取 2017-01-01 后队列清空 =="
curl -sS -X POST "$BASE/deliveries/2017-01-01" | jq .
curl -sS "$BASE/redeliveries" | jq .
