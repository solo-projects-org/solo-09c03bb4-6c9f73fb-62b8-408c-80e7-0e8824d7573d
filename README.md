# 桥墩同秒超振核查服务（FastAPI）

桥检组核查两个桥墩（`left` / `right`）是否在**同一 UTC 秒**同时超过峰值振动
阈值，以决定是否安排同步复测。数据用本地文件模拟两墩各自的日档：每墩 24 个
索引页连续覆盖全天（2026-12-06 UTC，每页 3600 秒，每秒一条峰值，左闭右开），
冻结清单（manifest）记录每页的秒段、可信峰值上界 `max_peak` 和 SHA-256。

## 判定规则

对查询窗口 `[start_sec, end_sec)` 内每秒：

- 页**打开并通过 SHA-256 校验**后才使用实测峰值；
- **缺页、摘要不符或读取失败**时，该页所有秒只能用清单里的可信上界 `max_peak`；
- 已验页中某秒的峰值为 `NaN` / `±Infinity` 时，该秒视为**缺测**：只有这一秒
  回退到该页上界，同一页其余秒照用实测值；
- 两墩在该秒都有**有限实测值且都 > 阈值** → `confirmed`，返回该秒与两个实测值；
  无穷值不构成实测，`NaN` 也不得因比较结果恒假而被当作排除；
- 任一墩当前可用值（实测或上界）≤ 阈值 → 该秒被排除；
- 其余秒为疑点秒。所有秒都能排除 → `not_happened`；否则 → `inconclusive`，
  返回合并后的疑点半开秒段及涉及的未验页（含 `not_attempted` / `missing` /
  `digest_mismatch` 状态和实际采用的上界）。
- `inconclusive` 时还会逐墩输出 `missing_measurement_intervals`：已验页里
  仍为疑点的缺测秒段（含该段所用页上界）。它与 `unverified_pages`（整页未验，
  需整页补档）分开列出，供桥检组分别补采和补档；两者不会混在同一列表。

**开页计数**：每次尝试开页都计入 `pages_opened`，无论成功与否；同一页在一次
查询内只尝试一次。预算循环：仍有疑点且额度有余时，继续打开覆盖最早疑点秒且
尚未尝试过的页；疑点页都已尝试过（如缺页/篡改）时即使额度剩余也终止。
每次查询的开页状态相互独立，清单只在启动时加载一次。

单秒窗口与整日窗口沿用同一开页规则和额度：预算仍按“尝试开页次数”计，
不会因窗口只有 1 秒而额外放宽或收紧。

## 目录结构

```
app/                 FastAPI 应用
  config.py          数据目录配置（DATA_DIR 环境变量）
  models.py          清单/页文件/响应的 Pydantic 模型
  manifest.py        清单加载、连续性校验、开页与 SHA-256 验证
  engine.py          预算化核查引擎（确认/排除/疑点、区间合并）
  main.py            路由 /query、/health
scripts/generate_data.py  生成模拟日档（含篡改页、缺页、NaN/Infinity 注入，确定性种子）
tests/test_api.py    端到端测试（17 项）
data/                生成的本地日档（left/、right/）
Dockerfile, docker-compose.yml
```

## Docker Compose 启动

```bash
python3 scripts/generate_data.py          # 首次先生成模拟数据（也可挂载已有数据）
docker compose up --build
# 服务监听 http://localhost:8000，文档 http://localhost:8000/docs
```

数据目录通过只读卷 `./data:/data:ro` 挂载，容器内由 `DATA_DIR=/data` 指向。

## 可试跑的 API 请求

日起点 `DAY_START = 1796112000`（2026-12-06T00:00:00Z），阈值统一用 5，
单位 mm/s。

```bash
# 1) 确认同秒超振：00:30:00Z 两墩实测 7.5 / 6.5（打开 2 页）
curl "http://localhost:8000/query?start_sec=1796112000&end_sec=1796115600&threshold=5&page_budget=10"

# 2) 可直接排除：该小时两墩上界均为 3.5 ≤ 5，开页数 0
curl "http://localhost:8000/query?start_sec=1796119200&end_sec=1796122800&threshold=5&page_budget=5"

# 3) 证据不足（额度小）：只开 1 页，返回疑点秒段与未验页
curl "http://localhost:8000/query?start_sec=1796130000&end_sec=1796133600&threshold=5&page_budget=1"

# 4) 摘要不符：right/page_005 清单摘要被故意写错，回退上界 10.0
curl "http://localhost:8000/query?start_sec=1796130000&end_sec=1796133600&threshold=5&page_budget=10"

# 5) 缺页：right/page_006 文件不存在，尝试计数 +1，回退上界 10.0
curl "http://localhost:8000/query?start_sec=1796133600&end_sec=1796137200&threshold=5&page_budget=10"

# 6) 正常实测（同页另一秒）：hour 8 偏移 31，两墩实测 8.8 / 8.9 → confirmed
curl "http://localhost:8000/query?start_sec=1796140800&end_sec=1796144400&threshold=5&page_budget=10"

# 7) 缺测（NaN）：hour 7 偏移 20，left 已验但该秒 NaN，right 实测 7.2 →
#    inconclusive，missing_measurement_intervals 单列 left 缺测秒及页上界 10.0
curl "http://localhost:8000/query?start_sec=1796137220&end_sec=1796137221&threshold=5&page_budget=10"

# 8) 缺测（+Infinity）：hour 8 偏移 30，left 该秒无穷值不得确认 →
#    inconclusive（left 上界 10.0，right 实测 9.9）
curl "http://localhost:8000/query?start_sec=1796140830&end_sec=1796140831&threshold=5&page_budget=10"

# 9) 低上界排除缺测：hour 9 偏移 40–41，left 为 NaN / -Infinity 但页上界 3.5 ≤ 5
#    → not_happened，零开页
curl "http://localhost:8000/query?start_sec=1796148000&end_sec=1796151600&threshold=5&page_budget=10"

# 10) 健康检查
curl "http://localhost:8000/health"
```

## 本地开发与自测（不用 Docker）

```bash
python3 scripts/generate_data.py
python3 -m uvicorn app.main:app --port 8000
python3 -I -m pytest tests/ -q        # -I 隔离模式，防止工作目录被植入模块
```

## 注入的模拟场景

| 位置 | 场景 |
| --- | --- |
| 两墩 `page_000`，秒 1800 | 实测 7.5 / 6.5，同时超 5 → 可确认 |
| 两墩 `page_005`，偏移 5–6 秒 | left 正常、right 清单 SHA-256 故意写错 → 摘要不符回退上界 |
| `right/page_006` | 清单在册但文件缺失 → 缺页回退上界 |
| `left/page_007` 偏移 0、20 | 已验页含 `NaN`，秒 20 缺测回退上界 10.0，不能确认 |
| `left/page_008` 偏移 30、31 | 偏移 30 为 `+Infinity` → 缺测不确认；偏移 31 两墩 8.8 / 8.9 → 可确认 |
| `left/page_009` 偏移 40、41 | `NaN` / `-Infinity`，页上界 3.5 → 仅凭上界即可排除 |
| 其余各页 | 峰值 0.2–2.8，上界 3.5 → 仅凭清单即可排除 |
