# 水文库验潮日档补交服务

闰秒表勘误后，为水文库补交受影响的验潮日档。FastAPI + SQLite 实现：
导入并**保留**验潮仪读数（原始 GPS 秒 + 水位），按 **UTC 日**交付 CSV，
支持正闰秒表整表更正、`23:59:60` 归当天、按补交清单重取销项。

## 设计要点

### 闰秒模型（`app/leap_seconds.py`，纯函数无 I/O）

- GPS 时间自纪元 `1980-01-06T00:00:00Z` 起连续计数，不含闰秒。
- 闰秒表条目 `{"date": "YYYY-MM-DD", "offset": N}` 表示该 UTC 日插入一个
  正闰秒，之后 GPS-UTC = N 秒。**每次只用一版表**：表带版本号，整表替换。
- 必须提交**完整连续的闰秒历史**：日期严格升序，第 i 条的 offset 必须为 i
  （从 1 开始逐条 +1）。省略此前闰秒会让闰秒前读数无法自洽地归入 UTC 日，
  故不连续/稀疏表一律退回；空表（无闰秒）合法。
- 设闰秒日为纪元后第 d 天、该闰秒后累计偏移 N（即本条 offset），则
  `23:59:60` 的 GPS 秒为 `leap_gps = (d+1)*86400 + N - 1`；该秒固定标记为
  当天 `23:59:60`（**归当天**）。
- Python 原生 `datetime` 不允许 second=60，用 `UtcInstant(is_leap=True)` 显式表达。
- 普通秒偏移 = 最近一个严格小于当前 GPS 秒的闰秒点的 offset（二分查找，O(log n)）。
- 闰秒日的日界区间长度为 86401 个 GPS 秒，普通日 86400；区间内每个 GPS 秒
  都映射回当天，相邻两天区间无缝衔接（往返一致，测试覆盖）。
- 已用真实 IERS 18 次闰秒历史核对：2016-12-31 闰秒点 = GPS 秒 1167264017，
  其下一秒 1167264018 即 2017-01-01T00:00:00Z。

### 补交判定（`app/db.py`）

- **按各日最近一次交付核对**：比对入库的交付明细（GPS 秒集合 + UTC 标签），
  只有「读数有增减」或「UTC 时刻变化」才列入补交清单；仅水位数值变化不入队。
- **换表不扫描历史内容**：先在闰秒表上算出两版映射不同的 GPS 段（纯计算，
  不碰读数/CSV），再只与 `deliveries` 的日期元数据求交。内容未变的历史日档
  （如远在闰秒之前的日子）不会进入清单。
- 段边界处同一 GPS 秒在新旧表可能落到不同 UTC 日，日界取两版标签的并集，避免漏日。
- **按现行表重取后销项**：`POST /deliveries/{day}` 重新取数、生成新版本交付，
  并从补交队列删除该日。当天没有读数时交付仅含表头的**空表**。
- **无效表退回并沿用原表**：先完整校验再写库，任何校验失败都在写库前抛错，
  旧表一行不动（返回 400）。

### 数据保留

- `readings` 表以 GPS 秒为主键保存**原始秒数**与水位；重复导入按 UPSERT 更新水位。
- 每次交付同时落 CSV 文件与 `delivery_items` 明细（含换算后的 UTC 时刻），
  历史交付版本全部保留，列表只展示每天最近一次。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查与现行表版本 |
| GET | `/leap-table/active` | 现行闰秒表 |
| PUT | `/leap-table` | 整表更正（无效退回 400，原表保留） |
| POST | `/readings/import` | 批量导入读数（原始 GPS 秒 + 水位） |
| GET | `/readings` | 读数列表（附现行表换算的 UTC 时刻） |
| POST | `/deliveries/{day}` | 按现行表交付该 UTC 日 CSV（无读数则空表），重取即销项 |
| GET | `/deliveries` | 各日最近一次交付 |
| GET | `/deliveries/{day}` | 某日最近一次交付元数据 |
| GET | `/deliveries/{day}/csv` | 某日最近一次 CSV 内容 |
| POST | `/depth-check` | 用指定交付号校核报送水深（同秒优先，否则相邻秒线性插值） |
| GET | `/redeliveries` | 补交清单 |

CSV 表头固定为 `gps_seconds,utc_timestamp,water_level`，同时保留原始秒数与换算时刻。

## 水深校核（`POST /depth-check`）

海测组用**当时拿到的验潮日档**核对报送水深。请求传入日档交付号列表、
最大插值间隔（秒）、允许的水深误差，以及各测点的编号、GPS 秒、原水深、
报送水深。日档水位以**海图基准面为零**，复算水深 = 原水深 − 潮位。

### 取值与插值规则（`app/verification.py`，纯逻辑无 I/O）

- **同秒优先**：先取与测点同 GPS 秒的水位；没有同秒读数时，取测点前后
  最近的两个 GPS 秒水位做线性插值
  `level = l0 + (l1-l0)·(g-g0)/(g1-g0)`。
- **多档一致性**：所需秒在指定的多份交付中水位**完全一致**才可使用，
  响应保留每个交付号；存在异值即判冲突，列出冲突交付号，**不跳过该秒**
  改取更远读数。
- **缺端/超限不可复算**：前（后）侧缺读数、任一端与测点间隔超过
  `max_gap_seconds`，都只返回原因（`side_missing` / `no_neighbor` /
  `gap_exceeded` / `conflict`），不返回复算值。
- **超差判定**：按 `|复算水深 − 报送水深|` 与 `tolerance` 比较（边界含等于），
  逐点返回 `within_tolerance`。
- **钉版**：只读取请求列出的 `delivery_ids`。即使同一日档后来重交产生
  新版本，旧交付号的 `delivery_items` 明细不变，校核结果可复现。
- **不扫整天明细**：每个测点仅做同秒点查与前/后邻点查（`MAX/MIN` 各一次），
  配合 `delivery_items(gps_seconds)` 单列索引；抽查短测线不逐条扫描整天数据。

### 响应要点

可核对的点给出 `method`（`exact`/`interpolated`）、`tide_level`、
`recomputed_depth`、`abs_diff`、`within_tolerance`、`readings_used`
（含每个读数的交付号、GPS 秒、水位与 `exact/before/after` 角色）及插值参数；
无法核对的点只给 `reason_code`、`reason` 与冲突交付号。

### 跨日校核请求示例

完整可运行脚本见 [`examples/depth_check_walkthrough.sh`](examples/depth_check_walkthrough.sh)，
覆盖**跨 UTC 日插值**、同秒核对、间隔超限、缺端点、异值冲突与重交钉版。
手工请求（测点 1167395401 位于 2017-01-02 与 2017-01-03 两份日档之间）：

```bash
curl -X POST http://127.0.0.1:8000/depth-check \
  -H 'Content-Type: application/json' \
  -d '{
    "delivery_ids": [1, 2],
    "max_gap_seconds": 50000,
    "tolerance": 0.30,
    "points": [
      {"point_id": "CROSS-01", "gps_seconds": 1167395401,
       "original_depth": 13.50, "reported_depth": 10.00}
    ]
  }'
# 前端点水位 3.00、后端点 4.00，中点插值潮位 3.50；
# 复算水深 = 13.50 − 3.50 = 10.00，与报送差 0，合格
```

## 用 Docker Compose 启动

```bash
docker compose up -d --build
docker compose logs -f tide-archive
# 服务监听 http://127.0.0.1:8000 ，数据持久化在命名卷 tide-data (/data)
```

停止与清理：

```bash
docker compose down          # 保留数据卷
docker compose down -v       # 连数据卷一起删除
```

## 请求示例

完整可运行脚本见 [`examples/api_walkthrough.sh`](examples/api_walkthrough.sh)，
覆盖**跨闰秒取档**与**换表补交**两条主线，配套数据：

- `examples/leap_table_iers_2016.json`：IERS 截至 2016 的 18 次正闰秒表
- `examples/leap_table_corrected_2017.json`：把末次闰秒更正到 2017-06-30 的勘误表

水深校核的完整示例见
[`examples/depth_check_walkthrough.sh`](examples/depth_check_walkthrough.sh)
（含跨日校核）。

启动服务后直接运行：

```bash
./examples/api_walkthrough.sh
./examples/depth_check_walkthrough.sh
```

### 跨闰秒取档（手工请求）

```bash
# 1) 装入完整连续闰秒表（这里用示例 IERS 18 次闰秒文件）
curl -X PUT http://127.0.0.1:8000/leap-table \
  -H 'Content-Type: application/json' \
  -d "{\"entries\": $(jq -c . examples/leap_table_iers_2016.json)}"

# 2) 导入跨闰秒三读数（...59 / ...60 / 次日 00:00）
curl -X POST http://127.0.0.1:8000/readings/import \
  -H 'Content-Type: application/json' \
  -d '{"readings": [
    {"gps_seconds": 1167264016, "water_level": 2.10},
    {"gps_seconds": 1167264017, "water_level": 2.20},
    {"gps_seconds": 1167264018, "water_level": 2.30}
  ]}'

# 3) 交付当天（60 归当天）与次日
curl -X POST http://127.0.0.1:8000/deliveries/2016-12-31
curl http://127.0.0.1:8000/deliveries/2016-12-31/csv
# gps_seconds,utc_timestamp,water_level
# 1167264016,2016-12-31T23:59:59Z,2.1
# 1167264017,2016-12-31T23:59:60Z,2.2
```

### 换表补交（手工请求）

```bash
# 整表更正（末次闰秒日移到 2017-06-30），响应直接给出受影响已交付日
curl -X PUT http://127.0.0.1:8000/leap-table \
  -H 'Content-Type: application/json' \
  -d "{\"entries\": $(jq -c . examples/leap_table_corrected_2017.json)}"

curl http://127.0.0.1:8000/redeliveries        # 查看补交清单
curl -X POST http://127.0.0.1:8000/deliveries/2016-12-31   # 按现行表重取并销项
```

## 本地开发与测试

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest httpx
.venv/bin/python -m pytest -q
```

测试共 68 个：闰秒换算/校验纯逻辑（含真实 IERS 数据与日界往返）、
跨闰秒取档、空表、无效表退回、读数增减与 UTC 时刻变化触发补交、
仅水位变化不触发、换表只列受影响日且重取销项，以及水深校核的同秒取值、
线性插值（含跨日）、异值冲突不跳秒、缺端/间隔超限、重交钉版、
请求校验与索引点查等端到端场景。
