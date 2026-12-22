# V2.0–V2.2 · 智能补货与供应链决策工作台

在原有 Agent 评测与只读回放之外，新增一个中文的离线供应链工作台。它只使用合成数据和本地
SQLite，**不调用任何真实模型/API**；原有 `app.py`、`economy run/eval`、`eval_v1`、
`retest_v1` 和历史结果继续保留。`supply_app.py` 是新入口：

```bash
python -m streamlit run supply_app.py
```

首次启动自动建立 `.supply_data/workbench.sqlite3` 并载入演示数据；也可用环境变量
`SUPPLY_DB_PATH` 指定本地库。侧栏“载入/恢复合成演示数据”重置演示（仅本机演示库）。
所需依赖：Python 3.11+、pydantic、streamlit、pandas、pytest；`.xlsx` 模板读写用标准库
`zipfile`/XML 实现，不依赖 openpyxl。

## 入口与页面

| 页面 | 做什么 |
|---|---|
| 经营概览 | 按运行/情景/种子/策略/商品/日期筛选；缺货、报废、周转、毛利、预测误差；整局净收益单列；商品对比；缺货事后下钻到当天库存与下单；异常中心；V2.0 日库存核对；导出 CSV |
| 补货决策 | 逐 SKU 展示历史已观察销量、预测、预计结转、安全库存、再订货点、初始建议、上限/资金裁剪、最终建议；同时显示“今天一件没卖时最多剩”与“预计明早结转”两种口径；同一天六策略并列 |
| 采购与收货 | 从可见仿真快照新建独立沙盒；确认模拟采购单；分批收货；幂等重复确认/重复收货；超收拒绝；手动业务日推进；异常、事件与复盘 |
| 分析助手 | 离线确定性关键词路由（非大模型）＋白名单只读工具；缺货变化、解释建议、追查逾期、动态库存周报；不执行任意 SQL/不改账 |
| 数据导入与检查 | CSV 多文件或真正 `.xlsx`；预览通过/错误行、字段、原因、修正建议；异常表下载；原子入账；导入历史 |

三分钟演示见 [V2_DEMO_SCRIPT.md](V2_DEMO_SCRIPT.md)。数据管理、导入模板和数据口径见下文。

## 三类数据与流程

```mermaid
flowchart LR
  A[V2.0 CSV / XLSX] -->|预览校验→原子入账| B[(SQLite 导入账本)]
  B --> C[经营概览 / 日库存核对]
  D[V2.1 开发 World<br/>种子 301/302] --> E[(sim_* 配对仿真)]
  E --> F[补货决策 / 策略对照]
  E --> G[从可见快照创建沙盒]
  G --> H[(sandbox_* 独立副本)]
  H --> I[模拟采购 / 分批收货 / 逾期 / 复盘]
  C --> J[只读分析助手 / 周报]
  F --> J
  I --> J
```

改造前：`economy run/eval` 产生只读运行文件，`app.py` 回放。改造后：原有流程原样保留，
另增 V2.0 导入账本、V2.1 `v2_development` 六策略配对、V2.2 交互采购沙盒；三者用不同的表
族和 ID 隔离，沙盒不改写仿真或历史指标。

## 数据导入与核心表

模板/样例（同一份六表，CSV 目录和真正的 Excel 工作簿都有）：

- `templates/v2/csv/{template,valid,invalid}/`：`catalog`、`purchase_orders`、
  `purchase_order_lines`、`receipt_batches`、`sales`、`inventory_moves`
- `templates/v2/excel/supply_template.xlsx`、`supply_valid.xlsx`、`supply_invalid.xlsx`

日期统一用**仿真日整数**（D1、D2…），金额统一为**整数分**。库存流水 `quantity` 带符号：
opening/receipt 为正，sale/expiry/terminal 为负；`source_ref` 把 sale/receipt 流水指向
单据。有效样例的库存等式（饭团 D2）：`0 期初 + 15 入库 − 12 销售 − 3 过期 − 0 末日清理 = 0 期末`。

校验在写入前完成，错误行不入账；检查必填、未知 SKU、重复业务键、日期/数量、金额
（`revenue = units_sold × 公开售价`、订单总额=行合计）、收货是否超订单行、收货/销售与
库存流水是否一致、期初是否承接上日期末、是否出现负库存。同键同值重导跳过，同键不同值
报冲突，不覆盖已入账数据；幂等依据是业务键，不是文件名。有效样例重导 45 行全部识别为
已存在、写入 0 行。

核心表关系（金额均为整数分；有主外键/唯一约束）：

```text
catalog(sku) 1─n purchase_order_lines(order_id,line_no) 1─n receipt_batches(receipt_id)
purchase_orders(order_id) 1─n purchase_order_lines
sales(sale_id) ── source_ref ── inventory_moves(move_id)   （receipt 同理引用 receipt_id）
import_batches(1) ─n catalog / purchase_orders / receipt_batches / sales / inventory_moves
sim_runs ─n sim_episodes ─n sim_days / sim_daily / sim_plans / sim_snapshots
sandboxes ─n sandbox_suggestions / sandbox_orders ─n sandbox_order_lines ─n sandbox_receipts
sandboxes ─n sandbox_lots / sandbox_inventory_moves / sandbox_cash_moves / sandbox_events
```

页面/报表实际使用的 SQL 在 `supply/sql/`：

- `daily_inventory_check.sql`：日库存核对，`期初 + 入库 + 调整 − 销售 − 过期 − 末日清理 = 期末`，并检查次日期初衔接；
- `product_metrics.sql`：先聚合 sales 再连接 catalog，计算销量、收入、COGS、毛利；
- `purchase_open_overdue.sql`：先按订单行汇总收货（避免多次收货重复计算订单量），再列未交/到期/逾期；
- `handcalc_onigiri_day2.sql`：独立手算样例。

独立 SQLite 复算（`runtime/ael_v22.sqlite3` 由下方 `seed-demo` 生成）：

```bash
sqlite3 runtime/ael_v22.sqlite3 < supply/sql/handcalc_onigiri_day2.sql
# opening_qty=0 | receipt_qty=15 | sold_qty=12 | expired_qty=3 | terminal_qty=0 | closing_qty=0
```

`docs/v2_supply_review.xlsx` 的“复核样例”页用 SUMIFS 引用“库存流水”页，C 列为
独立 SQL/界面期望值；例如 `=SUMIFS('库存流水'!$E:$E,'库存流水'!$B:$B,2,'库存流水'!$C:$C,
"onigiri",'库存流水'!$D:$D,"receipt")` 应为 15。期末公式对带符号流水求和并计入
adjustment；全天净变动公式剔除 opening。该工作簿还有逐局、分 SKU、策略汇总、
预测误差、库存流水、日库存核对、商品指标与指标字典页。
本机没有 Excel/LibreOffice/等价计算引擎；专项测试读取工作簿中的实际公式文本，用受控的
SUMIFS 计算器核对（含非零期初与非零 adjustment），未做 Excel 实机重算。

## V2.1 策略与公开开发对照

新策略在 `supply/strategies.py`，全部只读取当日 `ObservationSnapshot`、只用已发生销量与
已发布公告；参数在看结果前固定（`v2.1-policy-1`），未按本轮结果挑参。

- **固定量**：每天 20/15/25（公开先验），无需求预测，预测误差显示“不适用（无显式预测）”。
- **A / B**：原历史 7 日平均与公告调整策略，原样复用。
- **SES（无缓冲）**：α=0.30；冷启动取公开先验；按时间顺序用全部已观察销量递推
  `level = α×销量 + (1−α)×level`；目标日预测 = level；无安全库存。
- **SES+安全库存**：与 SES **同一预测**；安全库存 = `ceil(0.5 × 近≤7日销量总体标准差)`；
  饭团（保质期 1 天）缓冲为 0，面包（2 天）缓冲最多 `ceil(0.25×预测)`。再订货点/目标 =
  `ceil(level) + 安全库存`；预计结转低于再订货点才补至目标，`初始建议 = max(0, 再订货点 − 预计结转)`。
- **提前期/取整**：今日下单、次晨到货（提前期 1 天），每日一次；数量向上取整；每单品每单
  上限 80 件，再按现金 `fit_to_budget` 比例向下取整。
- **C Mock**：原 C 的离线 valid Mock 工具调用链，`prompt_version=c-v2`；仅说明流程可执行，不是真实模型成绩。

公开开发集 `v2_development`：情景 `steady` / `sudden_closure` / `retraction_overlap`，
新种子 301/302，每局 30 天，共 6 场 × 6 策略 = 36 局。同一情景种子的 6 策略共享同一
不可变 World 外生需求与初始状态，各自只看到自身经营产生的历史；旧 `eval_v1`、
`retest_v1` 和历史结果未改，也不混入本表。复跑：

```bash
python -m supply.cli build-examples --out examples/v2_supply --templates templates/v2
```

本批结果（6 局合计/均值，需求合计 10,467 件；`examples/v2_supply/v2_strategy_summary.csv`）：

| 策略 | 缺货率（未满足/需求） | 报废率（过期/到货） | 整局净收益均值（元） | 预测 MAE（件） | WAPE |
|---|---:|---:|---:|---:|---:|
| 固定量 | 4.48% (469) | 4.84% (523) | 2,699.67 | 不适用 | 不适用 |
| A | 18.46% (1,932) | 2.15% (188) | 2,439.33 | 4.68 | 24.19% |
| B | 16.66% (1,744) | 2.49% (223) | 2,493.33 | 4.43 | 22.90% |
| SES | 17.37% (1,818) | 2.41% (214) | 2,475.50 | 4.60 | 23.81% |
| SES+安全库存 | 12.38% (1,296) | 2.28% (215) | 2,644.67 | 4.29 | 22.19% |
| C Mock | 16.66% (1,744) | 2.49% (223) | 2,493.33 | 不适用 | 不适用 |

取舍：本批固定量的缺货率最低、净收益均值最高，但报废率也最高；SES+SS 把 SES 的缺货率从
17.37% 降到 12.38%，净收益均值比固定量低 55.00 元。若业务更看重避免缺货，可先评估
安全库存策略；若更看重低报废/高净收益，固定量在这批合成数据更好。这只是本轮 6 局、
参数预设的配对结果，不是现实因果或采购承诺；固定量/C 无显式预测，不能计算预测误差。
C Mock 等于 B 是离线 Mock 复制参考订单的设定，不能宣称大模型胜出。

旧报告 `REPORT.md` 中“三局历史对照：总缺货 1,072→477、饭团多缺 38 件”是此前真实模型
版本的公开历史结果，只作为问题引入；它不属于本轮 V2 开发集，本文没有把它混入新结果。

## 指标字典

| 指标 | 口径/分母 | 空/零分母 |
|---|---|---|
| 库存核对 | 期初 + 入库 + 调整 − 销售 − 过期 − 末日清理 = 期末；次日期初 = 上日期末；“末日清理”独立于“过期” | 缺行/不平=异常 |
| 缺货率 | 合计未满足量 / 合计需求量（先按日汇总再相除，非日比率平均） | 分母 0=不可计算 |
| 报废率 | 合计过期量 / 合计到货量（received） | 分母 0=不可计算 |
| 库存周转天数 | 平均 available×单位成本（日初到货后、销售前）/ 平均日销售成本；观察日×SKU | 无销售成本=不可计算 |
| 毛利率 | (Σ已售量×公开售价 − Σ已售量×单位成本) / 销售收入 | 收入 0=不可计算 |
| 仿真净收益 | 期末现金 − 初始现金，仅完整局；不按日期/SKU 子期求和 | 子期不展示 |
| 预测误差 MAE/WAPE | 预测生成日 d 对目标日 d+1；MAE=平均绝对误差（件），WAPE=Σ绝对误差/Σ事后真实需求（sim_daily.demand）；预测输入只用当时可见销量 | 固定量/C 无显式预测=不适用 |
| 采购按期足量率 | 到期日前含当日累计实收 ≥ 订单确认量的到期行 / 已到期订单行；未到期不入分母 | 无到期行=不可计算 |

导入账本只有已观察 `sales`/`sold_out`，没有真实需求；导入数据的缺货率、预测误差不编造，
显示不可计算/N/A。仿真中的真实需求只用于事后误差/缺货评估，预测与下单输入只用当时可见的
历史已观察销量（受缺货截断），不进入决策前瞻。

## 异常与采购闭环

异常中心把四类问题放在一张表：**缺货风险**（预计结转 vs 再订货点/建议量、确认与已收状态）、
**即将过期/已过期**（批次到期日 vs 当前业务日）、**到期未收齐**（到期日含当日累计实收，
逾期未齐、逾期补齐与历史未按期）、**导入差异**（待修正字段/原因/修正建议、未入账状态）。
每条都有触发依据、商品或单据、可采取动作和处理结果。

默认演示沙盒（`SB-0001`）来自 `fixed` / `steady` / seed 301 / D1 / `onigiri`，建议量 20 件。
确认时复核快照哈希、数量、80 件上限、现金和是否已有订单；同数量重复确认只返回原单，
不重复扣款。到 D2 只实收 15，D3 补 5：在到期日 D2 的“到期日前含当日累计”是 15/20，
所以即使 D3 补齐，该行的按期足量率仍是 0%，状态为“逾期补齐（历史未按期）”。重复提交
同一收货单号不会增加库存/流水，超收由业务规则拒绝；业务日只由按钮手动推进，刷新不推进。
沙盒只模拟采购/收货，不模拟销售，因此不能从沙盒库存声称收益提升；要比较经营结果必须
另做同条件重新仿真。

## 分析与周报

分析助手显著标注“离线规则路由（非大模型）”。意图路由只识别四类预设问题（缺货变化、
解释建议、追查逾期、库存周报），不把用户问题拼成 SQL；工具全部是参数化查询/已有计算
函数，只读，不创建采购单、不改库存。回答包含筛选、对照期、关键数字、明细来源、观察、
建议与限制；不能从数据证明的原因写明“待核实”。同一问题会随筛选、策略/商品变化、以及
沙盒新收货而变化；周报由当前数据动态生成，可下载 Markdown。任意 SQL/不支持问题会直接
说明限制。

## 验收与复跑

```bash
python -m supply.cli build-examples --out examples/v2_supply --templates templates/v2
python -m supply.cli seed-demo --db runtime/ael_v22.sqlite3 --force
python -m supply.cli sql-handcalc --db runtime/ael_v22.sqlite3
sqlite3 runtime/ael_v22.sqlite3 < supply/sql/handcalc_onigiri_day2.sql
SUPPLY_DB_PATH="$PWD/runtime/ael_v22.sqlite3" python -m streamlit run supply_app.py
python -m pytest -q tests/test_v2_workbench.py
python -m pytest -q
```

独立验收清单：正常样例可入账/错误行可定位/重导无重复；饭团 D2 手算与 SQL、界面一致且
末日清理不混入过期；改未来需求不改变新策略的当前建议；20→15→重复 15→次日补 5 的库存、
现金、未交、按期率在刷新后保持；同一助手问题切换筛选/完成收货后答案变化且不写库。
本机实际走通的路径与结果由交接材料 `proof/` 记录。

## 限制

全部为合成数据，不用于真实采购/库存改善结论；演示预测只用被缺货截断的已观察销量作代理；
沙盒不模拟销售；导入账本没有真实需求与未满足量；预测误差只在有显式预测的策略与有效
样本上计算；参数为事先固定，未做统计显著性；助手是四类问题的确定性路由，不是通用
自然语言模型；系统为单机单用户演示，不做登录权限、多租户、真实采购或云部署。
