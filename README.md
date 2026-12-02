# 集团内部转售 · 库存追查台（Flask + SQLite）

集团会计月末核对：一批货经内部逐级转售后，月底还在哪些公司有多少库存。
网页上传**单品种库存 CSV**（每笔交易一行），系统按**凭证底表**的现行买卖方
还原转售链，按买方公司汇总确认在库件数；凭证待核或与上游接不上的交易及其
下游库存单列待核，不计入确认合计。

## 功能一览

- **库存 CSV 上传 + 整表校验**：列 `交易号,调入件数,期末在库件数,上游交易号`
  （首笔留空上游），兼容常见中英文表头、UTF-8-BOM / GBK。五类问题整表拒绝并
  指出问题交易，**原库存表保持不变**：
  1. **缺凭证**——交易号未在凭证底表登记；
  2. **断链**——上游交易号不在本库存表内；
  3. **成环**——沿上游指针形成环路（含自环）；
  4. **公司不衔接**——上游凭证的买方 ≠ 本笔凭证的卖方；
  5. **数量超限**——本笔在库件数＋各直接下游调入件数 ＞ 本笔调入件数。
- **整表替换**：校验通过才在一个事务内“旧表置 replaced、新表置 active、翻转
  指针”；旧版本保留备查（库存表页可见历史版本）。
- **库存追查**：选首笔交易，按缩进层级展示每笔转售及其上游（卖方→买方取自
  现行凭证底表），有效交易的期末在库**按买方公司汇总**为确认合计。
- **凭证底表 / 更正入账**：网页表单或 CSV 按交易号更正买卖方、状态
  （正常/待核），留 `voucher_events` 审计事件；**新查询立即反映现行底表**。
- **待核单列**：凭证待核、或与上游衔接不上（上游买方≠本笔卖方）的交易，
  连同其全部下游库存单列待核；其余有效库存照常计入确认合计。
- **同一快照**：每次查询在同一个显式读事务（WAL 快照）内取库存表与凭证底表，
  明细与合计必然来自同一已提交状态；读不阻塞写，并发更正不影响进行中的查询。
- **JSON API**：`/api/inventory/current`、`/api/inventory/upload`、
  `/api/query/<首笔交易号>`、`/api/vouchers`、`/api/vouchers/<交易号>`（更正）、
  `/api/vouchers/upload`、`/healthz`。

## 快速开始（Docker Compose，推荐）

```bash
# 在项目根目录
docker compose up --build -d
# 首次启动容器入口会自动执行 scripts/load_samples.py --if-empty，
# 载入 samples/vouchers_2026-11.csv（10 笔凭证）+
# samples/inventory_resale_branch.csv（转售分支样例：T100 / T200 两条首笔链）
# 浏览器打开 http://localhost:8000
docker compose logs -f web
```

数据保存在 compose 命名卷 `resale-data`（容器内 `/app/data/inventory.db`）。
重新播种演示数据（会清空当前库）：

```bash
docker compose exec web python scripts/load_samples.py --reset
```

一键跑「转售分支追查 + 凭证更正」端到端试跑（55 项断言，见 `交付报告.md`）：

```bash
docker compose exec web python scripts/demo_flow.py --base http://127.0.0.1:8000 \
  --samples /app/samples
# 或在宿主机（已映射 8000 端口）：
bash scripts/demo_walkthrough.sh
```

## 本地直接运行（无 Docker）

```bash
python3 -m pip install --user -r requirements.txt   # 或建 venv 后安装
python3 scripts/load_samples.py --reset             # 播种样例到 ./data/inventory.db
python3 run.py                                      # http://127.0.0.1:8000
# 另一个终端：
bash scripts/demo_walkthrough.sh
python3 -m unittest discover -s tests -v            # 23 个测试
```

环境变量：`DB_PATH`（SQLite 路径，默认 `./data/inventory.db`）、
`PERIOD_MONTH`（默认 `2026-11`，单月数据）、`SECRET_KEY`。

## CSV 格式

### 库存表 `samples/inventory_resale_branch.csv`（转售分支样例）

| 列 | 说明 |
|---|---|
| `txn_no` | 交易号，须在凭证底表已登记，表内唯一 |
| `qty_in` | 调入件数，**正整数** |
| `qty_onhand` | 期末在库件数，**非负整数** |
| `upstream_txn_no` | 上游交易号；**首笔留空**（可有多条首笔链） |

样例为两条首笔链（T100 杭州链 6 笔、T200 广州链 2 笔，含上海→苏州/南京、
杭州→北京→天津分支），初始确认在库 T100 链 480 件、T200 链 380 件。
`samples/inventory_resale_adjust.csv` 是盘点调整后的合法整表（合计 530 件），
用于演示整表替换。

### 凭证底表 `samples/vouchers_2026-11.csv`

| 列 | 说明 |
|---|---|
| `txn_no` | 交易号（主键，更正按它合并） |
| `seller_id` / `seller_name` | 卖方公司编码 / 名称 |
| `buyer_id` / `buyer_name` | 买方公司编码 / 名称 |
| `status` | `正常(posted)` / `待核(pending)`；CSV 留空 = 不改动 |
| `txn_date` / `memo` | 可选 |

`samples/vouchers_supplement.csv` 演示 CSV 批量更正：把 T210 转待核。

### 失败样例（各演示一类整表拒绝）

| 文件 | 问题 | 问题交易 |
|---|---|---|
| `inventory_bad_missing_voucher.csv` | 缺凭证 | T999 未登记 |
| `inventory_bad_broken_chain.csv` | 断链 | T110 的上游 T999 不在表内 |
| `inventory_bad_cycle.csv` | 成环 | T300 ↔ T301 互指 |
| `inventory_bad_company_mismatch.csv` | 公司不衔接 | T120 卖方 C01 ≠ 上游 T110 买方 C02 |
| `inventory_bad_qty_overflow.csv` | 数量超限 | T100：在库 350＋下游 400＋300 ＞ 调入 1000 |

## 目录结构

```
app/
  __init__.py        # 应用工厂、过滤器注册
  wsgi.py / run.py   # gunicorn 入口 / 本地开发入口
  db.py              # SQLite schema、WAL 连接、读快照事务
  formatting.py      # 件数格式化
  routes.py          # 页面路由 + JSON API
  services/
    csvio.py         # CSV 编码/表头归一化/整数解析
    inventory.py     # 库存 CSV 解析、五类整表校验、事务内整表替换
    vouchers.py      # 凭证底表导入/更正入账、事件留痕
    query.py         # 转售链还原、待核传播、按买方公司汇总（纯函数）
  templates/ static/ # Jinja 页面与样式
samples/             # 转售分支样例 / 调整表 / 凭证与更正 / 五个失败样例
scripts/
  load_samples.py    # 样例播种（--reset/--if-empty）
  demo_flow.py       # 55 项断言的端到端 HTTP 试跑
  demo_walkthrough.sh# 一键等待 + 试跑包装
  docker-entrypoint.sh
tests/test_app.py    # 23 个 unittest（解析/校验/替换/追查/快照/Flask 全流程）
Dockerfile / docker-compose.yml / requirements.txt
交付报告.md          # 功能清单、实测结果、待完成事项
```

## 设计与边界说明

- 单月数据：`meta.period_month` 标记核对期间；库存表与凭证都挂同一期间。
- 件数全程整数；调入件数 > 0、在库件数 ≥ 0 在解析层强制。
- 库存表按版本物化（`inventory_tables` / `inventory_rows`）：整表替换是
  “先整版写入、再翻指针”的单事务；旧版本保留备查，不参与出数。
- 凭证底表（`vouchers`）独立于库存表：库存表上传时按当时底表校验；之后凭证
  更正入账只影响新查询的判定（状态与买卖方），不回改已入库的库存表。
- 查询一致性：查询页 / API 在 `db.read_snapshot` 的显式读事务内取数
  （WAL 快照），同一响应的明细与合计来自同一已提交状态。
- 本工具为月末核对辅助：不做会计分录、不连接总账 / 仓储系统；确认合计与
  待核清单供会计复核后入账。
