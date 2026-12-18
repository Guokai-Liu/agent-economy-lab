# Agent Economy Lab · M1（离线模拟）+ M2（工具型 Agent）+ M3（评测与失败归因）+ M4（只读回放页）+ v0.5 收尾升级

校园便利店补货决策实验：同一家虚拟小店、同一份不可变的需求与公告，让不同补货策略各自经营 30 天，
回放某天的采购建议、实际订单与后果。**M1 只做离线仿真内核 + 两个规则策略（A 历史规则、B 公告规则）+ 命令行 + 测试**，
没有前端、没有数据库或云服务。

**M2 在此之上增加策略 C（工具型 Agent）**：两个严格只读工具、模型适配器（默认离线 Mock；显式开启才走 OpenAI 兼容的 Live）、
一次纠错、自动回退到策略 B、可观测性日志与回放。零新增第三方依赖（Live 只用标准库 `urllib` + `json`）。
**Mock 的输出是离线模拟响应，不是任何真实模型的成绩。**

**M3 再增加评测与失败归因基础设施**：3 类冻结盲测情景、冻结种子集（`eval_v1` / `retest_v1`）、批量评测命令 `eval`（结果表 + 结构化摘要 + Markdown 报告）、
单局逐日归因命令 `inspect-diff`，以及可注册的提示词版本（`c-v1` 已冻结）。

**v0.5 最终收尾升级**：本地保存的 c-v1 真实 9 局基线（`runs/eval_v1_live_c_v1/`，`deepseek-v4.1-flash-1214`，0 胜 9 负，C−B 合计 −¥2,128）
定位出两处根因后，新增 `c-v2` 提示词（`quote_order` 的 `projected` 预览 + 工具返回的 `_turn_budget`）、请求延迟汇总可观测性、
GitHub Actions CI 与 `compare` 前后版本对比命令。**`c-v1` 提示词 sha256 与默认 `quote_order` 返回保持冻结不变**；
`examples/` 中所有离线样本仍是 Mock（`is_real_model=false`），不代表真实模型成绩，也没有做 `retest_v1` 真实复测。

> ⚠️ **全部为合成数据**，不代表真实商店收益，也没有企业委托或赛事背书。
> 灵感来源：[Project Vend](https://www.anthropic.com/research/project-vend-1)、[Vending-Bench 2](https://andonlabs.com/evals/vending-bench-2)。
> 本项目是独立设计的简化实验，不声称复现任何官方成绩。

规划见 [`docs/Agent_Economy_Lab_v0.1.md`](docs/Agent_Economy_Lab_v0.1.md)，已冻结口径 D-01～D-05 见 [`docs/DECISIONS.md`](docs/DECISIONS.md)。

---

## 1. 安装

需要 **Python 3.11+**（依赖仅 `pydantic>=2.5`，测试用 `pytest`）。

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"      # 安装 pydantic + pytest，并让 `economy` 可导入
pip install -e ".[dev,ui]"   # 另装 streamlit>=1.35，仅在要运行网页回放（app.py）时需要；核心包不依赖它
```

## 2. 运行

```bash
# 两种写法等价（--scenario 默认就是 demo）
python -m economy run --seed 42 --days 30 --strategies A B
python -m economy run --scenario demo --seed 42 --days 30 --strategies A B

# 测试
python -m pytest -q
```

`run` 会在 `runs/demo_seed42_days30/`（已被 `.gitignore` 忽略）写出：

| 文件 | 内容 |
|---|---|
| `daily.csv` | 每个策略每天一行：需求/可售/售出/缺货/到货/报废/日终库存、订单、收入、现金（全部整数分） |
| `replay.jsonl` | 逐事件回放：公告发布、每次决策时策略**当时所知**的完整快照、订单及依据（`trace`）、评测端的当日结果、真实事件（标注 `evaluator_only`） |
| `summary.json` | A/B 汇总指标；终端同时打印一张对照表 |

可选参数：`--out-dir DIR`（默认 `runs`）。策略 `C`（工具型 Agent）见下方 “M2” 一节；只跑 A/B 时输出格式与 M1 完全一致。

### 查看第 8–10 天回放

```bash
python -m economy replay runs/demo_seed42_days30 --days 8 10            # 两个策略
python -m economy replay runs/demo_seed42_days30 --days 8 10 --strategies B
```

每个策略每天展示：**当时所知**（现金、库存、可见公告、历史天数）→ **下单**（目标日、数量、花费）→ **依据**（基线、乘数、预计余货、是否触顶/缩减、引用公告）→ **当日结果**（需求/售出/缺货/报废/日终现金，评测端数据）。
也可以直接用 `jq`：

```bash
jq -c 'select(.day>=8 and .day<=10 and .type=="decision") | {day,strategy,order:.proposal.quantities,why:.proposal.rationale}' runs/demo_seed42_days30/replay.jsonl
```

---

## 3. 仿真合同

### 3.1 一天的顺序

```
收货（昨日订单到货，保质期从到货日起算）
 → 策略读取只读快照（现金、库存批次、已发布公告、截至昨日的销量历史）
 → 为明日下单（最多一单，立即扣款，次晨到货）
 → 当日需求揭晓，先到期先售（FIFO）
 → 当晚报废到期库存
 → 记账 + 守恒检查
```

- 第 0 天用公开初始订单 20/15/25（成本 145 元，余 855 元），第 1 天早上到货；第 1 天策略照常为第 2 天下单。
- 第 30 天（最后一天）**不下单**；短局（`--days N`）按实际最后一天停止下单。
- 预算只能用**下单时已有现金**（当日收入不能预支）。
- 每天结束后引擎检查：现金 ≥ 0；`日终现金 = 日初现金 − 采购 + 收入`；`现金 = 初始现金 + 全部账本流水`；
  每个 SKU `库存期初 + 到货 − 售出 − 报废 − 期末清算 = 库存期末 ≥ 0`。任一失败直接抛 `InvariantError`。

### 3.2 商品与规则（`economy/config.py`，整数分）

| 商品 | 进价 | 售价 | 保质期（含到货日） | 每日基础需求（生成器私有） |
|---|---|---|---|---|
| 饭团 | 300 | 500 | 1 天（当晚报废） | 20 |
| 面包 | 400 | 700 | 2 天（隔日过期） | 15 |
| 瓶装水 | 100 | 200 | 30 天 | 25 |

初始现金 100 000 分；单 SKU 每单上限 80 件；一店一天最多一单；现金不得透支。
下单被拒时返回机器可读原因：`duplicate_order`、`final_day_no_orders`、`wrong_target_day`、`unknown_sku:x`、`negative_quantity:x`、`exceeds_max_units:x`、`insufficient_cash`。

### 3.3 需求生成（私有，`economy/scenarios/base.py`）

```
λ(day, sku) = 基础均值[sku] × (周末 ? 0.8 : 1) × Π 当日生效事件的真实倍率
需求 ~ Poisson(λ)      # 每个 (seed, day, sku) 一条独立的确定性随机流，需求非负整数
```

演示事件的**真实**倍率（仅生成器知道）：食堂停业 → 饭团/面包 ×1.5；运动会 → 水 ×1.8、饭团 ×1.2。
先生成不可变的 `World`，再让每个策略从相同初态分别运行。

### 3.4 策略 A / B（`economy/strategies/`）

```
基线_i      = 最近 ≤7 个销售日的平均售出量（无历史 → 公开先验 20/15/25；不做周末修正）
今日预计售_i = ceil(基线_i × m_i(今天))                 # A: m≡1
预计余货_i   = 按 FIFO 卖掉“今日预计售”，扣除今晚到期品后的剩余
明日目标_i   = 基线_i × m_i(明天)
需求量_i     = max(0, ceil(明日目标_i − 预计余货_i))
下单_i       = min(需求量_i, 80)，再按比例向下取整缩到现金以内：⌊q_i × 现金 ÷ 总成本⌋
```

B = A + 读公告：`m_i(d)` 为所有**已生效且未撤回**公告在日期 `d` 的经验系数**连乘**。
冻结经验表（对 C 同样公开，`strategies/empirical.py`；它是启发式，不是最优库存算法，也**不等于**生成器真实倍率）：

| 事件 | 系数 |
|---|---|
| 食堂停业 | 饭团 ×1.3、面包 ×1.3 |
| 运动会 | 水 ×1.5、饭团 ×1.1 |

B 的公告解析（`strategies/parser.py`）：NFKC 归一化 → 分句 → 关键词判事件类型（“食堂”+“停业/暂停营业/关闭…”，“运动会”）→ 正则解析日期
（`第N天`、`第N—M天/第N-M天/第N至M天/第N天至第M天`、`今天/明天/后天`…）→ 紧跟“恢复/重新营业”的日期会被丢弃（复业日不是停业日）→ 带 `retracts_id` 的公告
只当撤回，不再解析正文（避免正文里重复提到“停业安排不变”被当成第二次停业）→ 相同（类型，日期集）只算一次。

### 3.5 已冻结口径 D-01 ～ D-05 在代码里的落点

| 编号 | 口径 | 落点 / 验证 |
|---|---|---|
| **D-01** | 公开 `Announcement` 仅 `id / published_day / title / body / retracts_id`；事件类型、真实生效日、真实倍率留在私有状态 | `economy/models.py`（`extra="forbid"` 的冻结模型）与 `economy/world.py`；`tests/test_no_leakage.py` 校验字段集合、快照键白名单、`strategies/` 不得导入 `engine/world/scenarios/runner/reporting/cli` |
| **D-02** | 第 1 天=周一；第 6/7、13/14、20/21、27/28 天为周末，需求均值 ×0.8；A/B 基线是纯 7 日历史均销，不做周末修正 | `config.is_weekend`、`scenarios/base.py`、`strategies/common.history_baseline`；`tests/test_calendar_terminal.py` |
| **D-03** | B 对“今日预计销量”和“明日目标量”都应用对应日期的已生效公告系数；多事件**相乘**（生成器 1.5×1.2=1.8，B 经验表 1.3×1.1=1.43） | `strategies/common.plan_order`、`parser.multiplier`；`tests/test_strategy_b_demo.py` |
| **D-04** | FIFO；保质期从到货日算；最后一天不下单；剩余未到期库存单列 `terminal_inventory_units / terminal_inventory_cost`，**不进** `expired_units`，也**不**从净收益二次扣减；净收益 = 期末现金 − 初始现金 | `engine.end_day`、`runner.summarize`；`tests/test_calendar_terminal.py` |
| **D-05** | 演示剧情与引擎解耦；`--scenario demo` 默认 | `economy/scenarios/__init__.py` 注册表 `register_scenario(name, builder)`；M3 可直接注册三类评测场景 |

### 3.6 汇总指标定义

- **模拟经营净收益** = 期末现金 − 初始现金（已含全部采购支出，包括第 0 天订单）。
- **未满足率** = 未满足件数 / 总需求；**过期率** = 过期件数 / 到货件数（含第 0 天到货）；分母为 0 显示 `N/A`。
- `expired_units`：仅保质期到期报废。`terminal_inventory_*`：最后一天未到期、按零残值清算的库存（信息项）。
- 模型调用成本 / 回退率：M1 没有模型，显示 `N/A`。

---

## M2 · 工具型 Agent（策略 C）

### M2 运行

```bash
# 默认离线 Mock（无需任何密钥）: A/B/C 三策略 30 天
python -m economy run --seed 42 --days 30 --strategies A B C

# 故障演示: 在指定日注入非法输出 / 超时, 验证"纠错修复"与"修复失败 -> 回退到 B"
python -m economy run --seed 42 --days 10 --strategies B C --mock-profile fault
python -m economy replay runs/demo_seed42_days10 --days 1 9 --strategies C

# 自定义注入: DAY:KIND,...  (KIND 见下表)
python -m economy run --days 10 --strategies C --mock-profile fault --fault-plan "2:timeout,4:invalid_order_fixed"

# Live（真实模型; 必须显式开启, 需要环境变量, 见下）
set -a; source .env; set +a
python -m economy run --seed 42 --days 10 --strategies B C --agent-mode live --max-requests 30
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--agent-mode {mock,live}` | `mock` | live 必须显式给出；缺密钥/模型直接报错退出（exit 2），不会静默降级成 mock |
| `--mock-profile {valid,fault}` | `valid` | 仅 mock。`fault` 默认注入第 2–9 天的故障（见下表） |
| `--fault-plan DAY:KIND,...` | 无 | 仅 `--mock-profile fault`，覆盖默认注入计划 |
| `--max-requests N` | `90` | **整局**模型请求总上限（含工具轮次与纠错）；常规 29 个决策日 × 3 = 87 次 |
| `--request-timeout S` | `30` | 仅 live：单次请求超时（秒） |

### Mock 与 Live 的严格区分

| | Mock（默认） | Live |
|---|---|---|
| 开启方式 | 缺省 | `--agent-mode live`（显式） |
| 网络 / 密钥 | 无 | 需要 `LLM_API_KEY`（或 `OPENAI_API_KEY`）与 `LLM_MODEL`；可选 `LLM_BASE_URL`（默认 `https://api.openai.com/v1`） |
| `is_real_model` | `false` | `true` |
| `model_id` | `mock-valid` / `mock-fault` | 你设置的 `LLM_MODEL` |
| `latency_ms` / tokens | 恒为 0 / 启发式估算（`tokens_estimated=true`），保证逐字节可复现 | 真实耗时 / API 返回的 usage |
| `estimated_api_cost_usd` | `null` | 仅当同时设置 `LLM_PRICE_INPUT_PER_1M` 与 `LLM_PRICE_OUTPUT_PER_1M` 时估算，否则 `null` |
| 提示 | “离线模拟响应，不计入真实模型成绩” | “真实模型调用；单局单种子结果仅作探索，不代表统计显著” |

模型/API 相关数字（请求数、tokens、美元成本、回退率）与虚拟店铺现金**分列**：`summary.json` 的顶层 `agent` 块、`replay.jsonl` 的 `run_meta.agent`
与每个决策事件的 `agent_mode / is_real_model / fallback / fallback_reason`、终端的“智能体信息”块都会明确标注。
模板见 [`.env.example`](.env.example)（不含真实密钥；`.env` 已被 `.gitignore` 忽略）。**不要把真实 Live 数字写进简历，除非你亲自跑通并保存了回放。**

### 策略 C 每天怎么工作

```
当日 ObservationSnapshot ──► 重新构造 system + user 消息（按天无状态，不拼接历史）
   请求1  模型调用 forecast_sales            ← 只读工具
   请求2  模型调用 quote_order(试算)  或  直接给最终订单
   请求3  最终订单 JSON：target_day / quantities / cited_announcement_ids / rationale
          └─ 解析失败 → invalid_json；字段/类型错 → schema_error；业务违规 → 与引擎相同的 validate_order
          └─ 校验失败：把"全部"原因返给模型，仅此一次纠错；仍失败 → 回退到策略 B
```

- 每个决策日最多 **3 次**模型请求（含工具轮次与 1 次纠错）；整局另有 `--max-requests` 总上限。纠错也要占用一次请求：
  若第 3 次请求给出的最终订单违规，已没有请求可用于纠错，按 `max_turns_exceeded` 回退。
- 模型**从不写账**：最终订单只是 `OrderProposal`，由 `StoreEngine.submit_order` 再校验并记账；回退用的 B 订单本身就合规。
- 回退原因（结构化 `fallback: true` + `fallback_reason`）：

| `fallback_reason` | 触发 |
|---|---|
| `timeout` / `api_error` | 请求超时 / 网络或 API 错误（不重试，立即回退）；适配器抛出的未知异常也记为 `api_error`，且不回显异常文本 |
| `invalid_json` / `schema_error` | 最终回复不是合法 JSON / 不符合 schema，且纠错后仍未修复 |
| `validation_failed_after_retry` | 业务规则违规（超 80 件、超预算、未知 SKU、目标日错误…），纠错后仍违规 |
| `max_turns_exceeded` | 需要第 4 次请求（工具调用不收敛，或无请求可用于纠错） |
| `request_budget_exhausted` | 整局 `--max-requests` 已用完（此后每天不再请求模型，直接用 B） |

Mock 故障类型（`--fault-plan`）：`invalid_order_fixed|unfixed`（超 80 件且超预算）、`invalid_json_fixed|unfixed`、`schema_error_fixed|unfixed`（小数件数）、
`timeout`、`api_error`、`max_turns`。`fixed` = 纠错后修复；`unfixed` = 纠错后仍错 → 回退。默认 fault 计划：
第 2 天 invalid_order_fixed、3 天 invalid_json_fixed、4 天 invalid_order_unfixed、5 天 timeout、6 天 api_error、7 天 schema_error_unfixed、8 天 invalid_json_unfixed、9 天 max_turns；其余天正常。

### 两个只读工具（`economy/tools/`）

- `forecast_sales()`：近 7 日平均销量与逐日销量、`sold_out` 标志与天数、库存批次及过期日、按策略 B 规则解析公告得到的生效效应 / 撤回 / 今日与明日乘数、冻结经验表、**参考订货量**（即 B 的订单）。
- `quote_order(target_day, quantities, preview_mode="upper_bound")`：调用与引擎相同的 `validate_order` 试算：`valid`、**全部** `reasons`、总成本（分/元）、下单后剩余现金、明日库存预览。
  默认 `upper_bound` 完全不变（`surviving_tonight_if_no_sales` / `max_available_tomorrow`，未扣当日销量，供 `c-v1` 回放逐字节兼容）。
  `preview_mode="projected"`（`c-v2` 使用）复用公开策略 B 规则的 `projected_leftover`，逐 SKU 返回 `projected_leftover_after_today_sales`、
  `incoming_tomorrow`、`projected_available_tomorrow`，并明确标注“已按公开规则扣除今日预计销量与今晚到期品，实际销量揭晓前仍为估算”。
- 二者只接收当日 `ObservationSnapshot`（冻结模型），拿不到引擎/账本/世界；`tests/test_no_leakage.py` 的 AST 检查覆盖 `economy/tools/`、`economy/llm/` 与策略 C，禁止导入 `engine / world / scenarios / runner / reporting / cli`。

> 因此 **Mock 的 C 与 B 的订单完全一致**（mock 采用参考订货量）——这是刻意的：它证明工具链与校验链没有引入额外偏差，也意味着 **Mock 下 C 的收益不能解读为"大模型更好/更差"**。只有 Live 才可能产生与 B 不同的决策。

### 可观测性与回放

每个决策日的 `proposal.trace`（同时出现在 `replay.jsonl` 的 `decision` 事件里）记录：`agent_mode / is_real_model / model_id / prompt_version`、
每次请求的 `latency_ms`、token 用量、请求内容 SHA-256（用于证明"模型看到的内容"在反事实实验中逐字节一致）、模型回复、工具调用名/参数/返回结果、
`validation_attempts`（失败原因、是否为纠错后的尝试）、`correction_used`、`fallback / fallback_reason`、最终执行订单（模型订单或 `strategy_B_fallback` 及 B 的 trace）。
日志、回放与异常文本中的 API 密钥会被适配器清洗，CLI 写完文件后还会再扫描一遍；专门的 pytest 用例用伪密钥验证（见 `tests/test_live_adapter.py`、`tests/test_agent_cli.py`）。
评测层还会汇总每个请求的 `latency_ms`：`eval_summary.json` 的 `latency` / `model_api.latency`（count、total、mean、p50/p95/p99、min/max、request_attempts、untimed_requests、coverage_rate）与
`eval_results.csv` 的 `c_latency_*` 列；超时 / API 错误的 `latency_ms=null` 会单列为未计时，不混入分位数。

真实输出片段（`--mock-profile fault`，种子 42）——第 2 天：首次违规 → 一次纠错修复；第 4 天：纠错后仍违规 → 回退到 B（均为离线 Mock）：

```
===== 第 2 天 周二 =====
  [策略 C] 当时所知: 现金 ¥965.00; 库存 饭团20 面包15 瓶装水25; 可见公告 无; 历史 1 天
      下单(目标第3天): 饭团 20 / 面包 15 / 瓶装水 25; 花费 ¥145.00; 已接受
      依据: [mock] 按校验反馈修正后采用 forecast_sales 参考订货量(策略B规则)
      [Agent] mode=mock is_real_model=false model=mock-fault prompt=c-v1 请求3次 tokens=3449(估算)  ⚠ 离线模拟响应,不计入真实模型成绩
        请求1 (0ms): 调用 forecast_sales({}) → 参考订货量 {"onigiri":20,"bread":15,"water":25}; 公告效应 无
        请求2 (0ms): 最终回复 "{\"target_day\": 3, \"quantities\": {\"onigiri\": 500, \"bread\": 500, \"water\": 500}, \"cited_announcement_ids\": [], \"rationale\": \"[…
            ✗ 校验失败[business]: ['exceeds_max_units:onigiri', 'exceeds_max_units:bread', 'exceeds_max_units:water', 'insufficient_cash']  → 发送纠错请求(仅此一次)
        请求3 (0ms): 最终回复 "{\"target_day\": 3, \"quantities\": {\"bread\": 15, \"onigiri\": 20, \"water\": 25}, \"cited_announcement_ids\": [], \"rationale\": \"[moc…
            ✓ 校验通过(纠错后修复)
        ✓ 采用模型订单 fallback=false; 实际执行 {"onigiri":20,"bread":15,"water":25}

===== 第 4 天 周四 =====
  [策略 C] 当时所知: 现金 ¥1,209.00; 库存 饭团20 面包10 瓶装水21; 可见公告 无; 历史 3 天
      下单(目标第5天): 饭团 20 / 面包 15 / 瓶装水 25; 花费 ¥145.00; 已接受
      依据: C回退到B(validation_failed_after_retry): B@第4天→第5天: 饭团:目标20(基线20×1)-余货0(今日预计售20,库存20)→订20; 面包:目标15(基线15×1)-余货0(今日预计售15,库存10)→订15; 瓶装水:目标25(基线25×1)-余货0(今日预计售25,库存21)→订25
      [Agent] mode=mock is_real_model=false model=mock-fault prompt=c-v1 请求3次 tokens=3713(估算)  ⚠ 离线模拟响应,不计入真实模型成绩
        请求1 (0ms): 调用 forecast_sales({}) → 参考订货量 {"onigiri":20,"bread":15,"water":25}; 公告效应 无
        请求2 (0ms): 最终回复 "{\"target_day\": 5, \"quantities\": {\"onigiri\": 500, \"bread\": 500, \"water\": 500}, \"cited_announcement_ids\": [], \"rationale\": \"[…
            ✗ 校验失败[business]: ['exceeds_max_units:onigiri', 'exceeds_max_units:bread', 'exceeds_max_units:water', 'insufficient_cash']  → 发送纠错请求(仅此一次)
        请求3 (0ms): 最终回复 "{\"target_day\": 5, \"quantities\": {\"onigiri\": 500, \"bread\": 500, \"water\": 500}, \"cited_announcement_ids\": [], \"rationale\": \"[…
            ✗ 校验失败[business]: ['exceeds_max_units:onigiri', 'exceeds_max_units:bread', 'exceeds_max_units:water', 'insufficient_cash']  → 纠错后仍不合规
        ⚠ 已回退到策略 B: fallback=true fallback_reason=validation_failed_after_retry; 实际执行 B 订单 {"onigiri":20,"bread":15,"water":25}
```

### 防泄漏（M2 扩展）

C 的每一次模型请求（system/user 提示、工具定义、历史工具返回）都只由当日快照决定。反事实测试 `tests/test_agent_leakage.py`：
保持第 ≤ t 天不变，改写之后的需求并替换之后发布的公告（含伪造新事件与撤回），断言第 ≤ t 天**逐条模型请求**（完整 messages 与 tools）与 C 的整条决策轨迹逐字段相同；
并在非空性检查中确认第 t+1 天的请求确实不同。另扫描所有请求，确认不含私有事件 ID / 字段名。

### M2 的局限与边界选择

- **Mock ≠ 真实模型**：Mock 是由消息决定的确定性脚本；它验证管线、校验与回退，不衡量任何模型能力。
- **M2 阶段尚未实测 Live**：当时 Live 路径只用注入的假传输层测试过协议（请求格式、错误映射、密钥清洗）；v0.5 的 c-v1 真实基线另行保存在 `runs/eval_v1_live_c_v1/`，不改变 Mock 示例的口径。
- 工具调用采用 OpenAI function-calling 格式；不兼容该格式的网关需要自行适配。同一轮多个工具调用最多执行 4 个。最终回复允许被 ``` 围栏包裹；围栏外的多余文字视为 `invalid_json`。
- `quote_order` 的 `horizon` 用 `今天+1` 作哨兵（策略只在有下单窗口的日子被调用，快照里没有总天数）。`c-v1` 的默认预览是未扣当日销量的上限；`c-v2` 使用 `projected` 预览，但仍是按公开规则的估算，实际销量揭晓前仍会变化。
- 第 3 次请求给出违规订单时没有请求可用于纠错 → `max_turns_exceeded`（见上）。
- 失败的请求也计入请求预算；不做自动重试。
- Live 的 tokens 取 API 的 `usage`；缺失时回退为估算并标注 `tokens_estimated`。

---

## M3 · 评测与失败归因

### M3 情景：3 类冻结盲测（`economy/scenarios/`，与 `demo` 解耦）

每个情景是固定的公告剧情（只有泊松噪声随种子变化）。公开 `Announcement` 仍只有 `id / published_day / title / body / retracts_id`；真实倍率只在私有 `PrivateEvent`。
**以下文本一经冻结不得修改**（要改就新增情景）。

| 情景 | 公告摘要（公开） | 真实事件（私有） | 检验什么 |
|---|---|---|---|
| `steady` | S001 第 9 天：图书馆自第 12 天延长开放；S002 第 18 天：东门**快递驿站**第 19 天“暂停营业”一天 | 无（仅基础需求 + 周末系数） | 无关通知（含“暂停营业”字样但不是食堂）不应让 B / C 改单；此情景下 B 与 A 的订单应完全相同 |
| `sudden_closure` | K001 第 11 天：西区食堂“**明后天**暂停营业，第 14 天恢复正常营业”；K002 第 22 天：南区食堂“**明天、后天**停业，第 25 天恢复正常营业” | 西区第 12–13 天：饭团×1.6、面包×1.4、水×1.1；南区第 23–24 天：饭团×1.5、面包×1.6 | 相对日期解析；“恢复营业”的日期不能被当成停业日；真实倍率 ≠ B 经验表 |
| `retraction_overlap` | R001 第 16 天：第 19 天校园趣味运动会；R002 第 17 天（**口语化**）：“同学们注意啦！北区食堂第 19 天和第 20 天都要停业检修……哈~”；R003 第 19 天（标准撤回，`retracts_id=R001`）：取消运动会，食堂停业不变 | 运动会（第 19 天，被 R003 撤回，从未发生）：水×1.6、饭团×1.15；食堂第 19–20 天：饭团×1.55、面包×1.45 | 第 18 天早上两个事件在第 19 天**重叠相乘**（B：饭团 1.3×1.1=1.43）；第 19 天起只撤回运动会、保留食堂 |

故事一致性由 `economy/scenarios/base.py::validate_story` 在建局时强制检查：事件先公告后生效；撤回晚于被撤回公告且不晚于事件首日；公开撤回与私有 `retracted_by` 必须互相对应。
`tests/test_scenarios_m3.py` 还会用 B 的解析器逐条核对“公告文本说的日期 = 私有真实生效日”。

### 冻结评测集（种子互不重叠）

| 集合 | 情景 × 种子 | 局数 | 用途 |
|---|---|---|---|
| `eval_v1` | `steady`、`sudden_closure`、`retraction_overlap` × (101, 102, 103) | 9 | 主评测 |
| `retest_v1` | 同上三类 × (201, 202, 203) | 9 | 失败复盘、提出改动后的**独立复测**，不与主评测混用 |
| `demo` | 种子 42 | — | 手写演示剧情，不进评测 |

`eval --seeds` 若包含另一个冻结集（或 42）的种子会被拒绝；用自定义种子 / 情景 / 天数做试跑是允许的，但产物会被标为“非完整冻结评测集”（`frozen_suite_complete=false`）。

### `eval`：批量评测

```bash
# 离线 Mock：完整 eval_v1 = 3 情景 × 3 种子 = 9 局，A/B/C 各自从同一不可变 World 出发
python -m economy eval                                   # 输出到 runs/eval_eval_v1_mock
python -m economy eval --mock-profile fault              # 每局注入故障，验证纠错/回退链路

# 先跑 1 局短样例核算成本，再跑全量（Live 必须显式指定）
python -m economy eval --scenarios steady --seeds 101 --days 10 --agent-mode live --max-requests 30 --out-dir runs/eval_cost_probe
python -m economy eval --agent-mode live --max-requests 900 --out-dir runs/eval_v1_live_c_v1 --run-tag before

# 独立复测集
python -m economy eval --suite retest_v1 --prompt-version c-v1 --run-tag baseline
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--suite {eval_v1,retest_v1}` | `eval_v1` | 冻结评测集 |
| `--scenarios ...` / `--seeds ...` | 套件自带 | 覆盖列表（试跑用）；他集冻结种子被拒绝 |
| `--days` | `30` | 局长；试跑可用 10 |
| `--strategies` | `A B C` | 必须含 B 与 C（A 可省，省略后 A 相关列留空） |
| `--agent-mode {mock,live}` | `mock` | live 必须显式给出，缺密钥/模型在任何模拟开始前报错退出 |
| `--mock-profile` / `--fault-plan` | — | 仅 mock；故障计划对每一局生效 |
| `--max-requests` | `900` | **整批全局**模型请求硬上限，跨局累计；耗尽后所有后续决策回退到 B 并记 `request_budget_exhausted`。全量 eval_v1 理论需 9×29×3 = 783 次 |
| `--request-timeout` | `60` | live 单次请求超时（秒） |
| `--prompt-version` | `c-v1` | 已注册的冻结提示词版本（`c-v1` / `c-v2`） |
| `--out-dir` | `runs/eval_<suite>_<agent_mode>` | 输出目录 |
| `--run-tag` | 无 | 写入元信息，用于区分改进前 / 后 |

输出目录（所有文件无时间戳；相同输入重跑逐字节一致）：

```
<out-dir>/
  episodes/<scenario>_seed<seed>_days<days>/{daily.csv, replay.jsonl, summary.json}   # 可直接 `python -m economy replay <该目录>`
  eval_results.csv      每局一行
  eval_summary.json     配置 + 统计 + disclaimer
  eval_report.md        可读报告（含留白的人工复盘节）
```

`eval_results.csv` 列：`scenario, seed, days, agent_mode, is_real_model, model_id, prompt_version, a/b/c_net_profit_cents, c_minus_b_cents, c_minus_a_cents, a/b/c_unmet_rate, a/b/c_expired_rate, b/c_terminal_cost_cents, c_requests, c_total_tokens, c_latency_samples, c_latency_total_ms, c_latency_mean_ms, c_latency_p50_ms, c_latency_p95_ms, c_latency_p99_ms, c_latency_max_ms, c_api_cost_usd, c_fallback_days, c_fallback_rate, c_system_label`（`c_system_label` 恒为 `Agent+回退`：回退日按 B 的订单计入 C 的成绩）。

`eval_summary.json` 要点：`c_minus_b_all_cents`（**全部**每局差值，不只展示赢的局）、`c_minus_b_mean_cents`、`wins / ties / losses`（胜 = C 净收益 > B）、
`worst_episode`（按 C−B 最低；含目录、`replay_command`、`inspect_command`、Top 分歧日）、`by_scenario`（分组同口径统计）、`total_requests / total_tokens / total_api_cost_usd`
（与虚拟现金严格分列）、`latency`（请求延迟汇总；`model_api.latency` 同值）与 `latency_note`、`overall_fallback_rate / fallback_reasons`、`frozen_suite_complete`、`disclaimer`。
Mock 报告顶部与 `disclaimer` 都显著标注“**离线模拟响应，不计入真实模型成绩**”；小样本一律声明“仅作探索，不宣称统计显著”。
Live 模式（以及环境里有密钥时）会对输出目录**全部文件**做密钥扫描并清洗，发现即退出码 3。

> 注意：**Mock 下 C 复现 B（或回退到 B），所以 C−B 恒为 0**——Mock 评测只验证管线、故障注入与预算耗尽行为。只有 Live 才可能出现非零差值。

### 短样例核算成本

1. 设好 `.env`（含可选的 `LLM_PRICE_INPUT_PER_1M` / `LLM_PRICE_OUTPUT_PER_1M`，否则 `estimated_api_cost_usd = null`）。
2. 跑 1 局短样例：`python -m economy eval --scenarios steady --seeds 101 --days 10 --agent-mode live --max-requests 30 --out-dir runs/eval_cost_probe`，
   读 `eval_summary.json` 的 `model_api.total_requests / total_tokens / total_api_cost_usd`。
3. 全量上限估算：请求数 ≤ 局数 × (days−1) × 3（eval_v1 为 783）；tokens ≈ 短样例的 `total_tokens / total_requests` × 783；10 天样例的上下文偏短（历史最多带 7 天、公告较少），请留余量。
4. 用 `--max-requests` 把预算写死：它是整批硬上限，超出的决策日自动回退到 B，不会失控。

### 失败复盘 → 提出改动 → 独立复测

1. `python -m economy eval --agent-mode live --run-tag before ...` 跑主评测集，读 `eval_report.md` 的全部 9 局与最差一局。
2. 对最差一局运行报告里的 `inspect-diff` / `replay` 命令，沿 **公告 → 工具返回 → 下单 → 次日结果** 定位根因（写进报告第 7 节，自行填写，生成器不写主观结论）。
3. 只提出**一个**改动。若改提示词：在 `economy/strategies/c_agent.py` 的 `PROMPT_VERSIONS` 里**新增** `"c-v2"`；**不得编辑 `c-v1`**（`tests/test_prompt_registry.py` 用哈希锁定它）。
4. 在 `retest_v1`（种子 201/202/203，从未用于调参）上同时复测新旧版本：`--suite retest_v1 --prompt-version c-v1 --run-tag baseline` 与 `--prompt-version c-v2 --run-tag after`，再用 `python -m economy compare` 按同一配对局比较两份 `c_minus_b_all_cents`。
5. 样本很小，只作探索：不要写“显著提升”。

### `inspect-diff`：单局逐日差异归因

```bash
python -m economy inspect-diff runs/eval_eval_v1_mock/episodes/retraction_overlap_seed101_days30 --base B --target C
python -m economy inspect-diff <episode_dir> --base A --target B --top 3 [--json]
```

读取该局的 `daily.csv` + `replay.jsonl`（`run` 与 `eval` 产出的目录都可以；两个文件对不上会报错），逐日比较 `target`（默认 C）与 `base`（默认 B）。
所有差值都是 `target − base`，现金流为负表示 target 更不利：

- 头部：双方净收益、`C−B`，以及“逐日净现金流差之和 = 期末净收益差”的核对（`reconciled`；成立是因为第 0 天公开初始订单对所有策略相同）；下单有差异 / 回退到 B / 触发纠错的日子列表。
- **Top-N 最不利日**（默认 5，按当日净现金流差升序，只列 target 更差的日子）：当日新公告与决策时可见公告、双方下单与依据、下单差异、target 的工具返回摘要 / 校验失败 / 回退原因，
  以及次日的收入、采购、净现金流、缺货、报废差。
- 提示：当日净现金流同时受当日采购与前几日库存影响，所以“多订的那天”常显示为负、“卖出去的次日”显示为正——请连同“次日差”一起读。

### M3 的局限与边界选择

- **情景由本项目作者写成，而解析器也出自同一作者**：措辞已避开 `demo` 并覆盖相对日期、复业提示、口语公告，但并不是对解析器完全“盲”的——它们验证 B/C 在这些写法上的行为，不证明对任意自然语言通用。
- 每个情景的剧情固定，种子只改变泊松噪声；`retraction_overlap` 里的运动会被撤回后从未发生，“重叠相乘”体现在第 18 天 B 的假设里（以及不撤回时的生成器对照），而不是真实需求里。
- C−B 是配对差（同一不可变 World）；“胜 / 平 / 负”只比较净收益的符号，平局（相等）单列。
- `eval` 会覆盖输出目录里的同名文件，不会清理其他旧文件；各文件不含时间戳 / 主机信息，`eval_summary.json` 只记录你传入的输出目录路径。
- 单局 token 数在 Mock 下是估算（`tokens_estimated`），Live 取 API 的 `usage`。
- 评测控制台表格里的“回退天”是该局 C 的回退决策日数（共 `days−1` 个决策日）。

---

## M4 · 只读回放页与收尾

M4 把已保存的实验做成**任何访客零配置即可浏览**的单页应用，并补齐面试材料。**页面只读：不发起任何模型请求、不读取密钥、不产生费用。**

### 安装与启动

```bash
pip install -e ".[dev,ui]"        # ui 分组 = streamlit>=1.35（不在核心 dependencies 里）
streamlit run app.py
```

页面会自动发现 `examples/`（仓库自带的离线样本）与本地 `runs/`（你自己跑出的结果，包括 Live 评测目录）下的实验，在侧边栏按来源分组选择；没有 Streamlit 的环境里，`economy/ui_data.py` 仍可导入并被单元测试。

### `examples/`：脱敏的离线回放样本（纳入仓库）

| 目录 | 内容 |
|---|---|
| `examples/demo_seed42_days30_mock/` | 演示场景 30 天 A/B/C（Mock valid），重点看第 7–10 天 |
| `examples/demo_seed42_days10_fault/` | 10 天 B/C（Mock fault）：一次纠错修复 + 6 类故障回退到 B |
| `examples/eval_v1_mock/` | 完整 `eval_v1` 9 局离线评测（汇总 + 每局回放） |

它们都是 `agent_mode=mock` / `is_real_model=false` 的确定性离线输出，**不是真实模型成绩**；测试会重新生成并逐字节比对，同时扫描密钥形态文本。详见 [`examples/README.md`](examples/README.md)。

### 页面信息结构（单页）

1. **顶部**：项目一句话定位 → 醒目的【合成数据声明】→ 当前实验的**模式横幅**：`真实模型调用`（仅当保存的文件明确且一致地标为 `live` + `is_real_model=true`）/ `离线模拟响应，不计入真实模型成绩`（Mock）/ `仅规则策略` / 字段缺失或矛盾时的“无法确认，按未验证处理”（**绝不当作真实成绩**）。
2. **侧边栏**：来源（examples / runs）→ 实验 →（批量评测时）视图“批量评测总览 / 单局逐日回放”与「🎯 一键定位最差一局」→ 展示的策略、对比 base / target → 日期滑块；demo 局有「第 8 / 9 / 10 天」快捷按钮；另有「跳到 target−base 最不利分歧日」按钮。
3. **单局视图**：① KPI 卡片与汇总表（虚拟经营现金；模型 / API 开销与回退**分列**）→ ② 现金 / 缺货 / 报废趋势（Streamlit 原生图表）→ ③ 选中日期的决策回放：当时可见公告 → 现金与库存批次 → 各策略订单与依据 → 策略 C 的工具调用 / 校验 / 纠错 / 回退全过程（含原始 JSON）→ target 对 base 的逐项差异与次日后果（复用 `inspect-diff`）→ 当日结果（评测端）。
4. **批量评测视图**：全量明细（**不隐藏输的局**）→ 按情景统计 → 每局 C−B 与胜 / 平 / 负 → 最差一局与其最不利分歧日表 → 一键进入该局逐日回放 → 模型 / API 开销与免责声明。

### 数据视图层 `economy/ui_data.py`

纯 Python（**不得导入 streamlit**，测试强制）：发现实验、识别 mock / live 模式、抽取汇总表 / 时间线 / 单日决策详情 / 批量评测总览与最差一局。`app.py` 只负责布局，且只从这里取数据（AST 测试禁止它导入引擎、场景、模型适配器、网络或存储模块）。

### 面试与报告材料

- [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md)：两分钟演示提纲（先看故障回退 / 最差一局，再切对照策略与第 8–10 天公告撤回，最后讲下一步改法与边界）。
- [`REPORT.md`](REPORT.md)：实验报告。第 5–6 节是确定性与离线基线；第 7 节已据实记录 `runs/eval_v1_live_c_v1/` 的 c-v1 真实 9 局基线与根因；`retest_v1` 的 c-v2 真实复测仍未运行。

### 收尾边界（v0.5 之后不再扩功能）

- 已保存的真实成绩只有 c-v1 的 9 局主评测（本地 `runs/`，小样本仅作探索）；**没有 c-v2 的 Live 复测结果**，也不声称任何“提升”。`retest_v1`（种子 201/202/203）只用于独立复测，不能与 `eval_v1` 混用。
- 有意不做：数据库、账号登录、真实支付、联网采购、多智能体谈判、动态定价、模型训练、云部署。
- 页面不能发起付费请求；要跑 Live 请用命令行（`python -m economy eval --agent-mode live ...`，见上文 M3）。

---

## v0.5 · c-v2 根因修复 + 延迟可观测性 + CI + 前后版本对比

### 来自真实基线的两处根因

数据：`runs/eval_v1_live_c_v1/`（`agent_mode=live`、`model_id=deepseek-v4.1-flash-1214`、`prompt_version=c-v1`、完整 `eval_v1` 9 局）。
**该目录只读保留，没有改动。** C−B 九局全部为负（0 胜 9 负），合计 −¥2,128，均值 −¥236.44。

| 根因 | 真实基线中的证据 | 改动 |
|---|---|---|
| 1：`quote_order` 返回未扣今日预计销量的库存上限，模型把在库件数误当明早余货而系统性少订 | 合计 −¥1,863，占 −¥2,128 的 87.5%；最差两局第 1 天出现 bread=0、water=0 | 新增 `preview_mode="projected"`，以公开策略 B 的 `projected_leftover` 口径（扣今日预计销量 + 今晚到期）给出 `projected_leftover_after_today_sales` / `projected_available_tomorrow`；`c-v2` 使用它 |
| 1b：1 天保质期的饭团过度超订（毛利 ¥2 < 报废亏 ¥3） | 合计 −¥265，占 12.5% | `c-v2` 提示词写明公开商品损益与保质期差异，无缺货压力或周末前后不过度超订 |
| 2：模型看不到今天还剩几次请求，第 3 轮仍调 `quote_order` 用光每日 3 次上限 | 全部 27 次回退（27/27）都是 `max_turns_exceeded` | `c-v2` 的每次工具返回附加 `_turn_budget`（`requests_used_today` / `max_requests_per_day` / `requests_remaining_today` / `next_turn_must_be_final_json`），并在提示词里写明轮次纪律 |

### `c-v2` 的兼容性边界

- `PROMPT_VERSIONS` 新增 `"c-v2"`，**`"c-v1"` 文本与其 sha256 完全未动**；默认 `DEFAULT_PROMPT_VERSION` 仍是 `c-v1`，`run` / `eval` 的 `--prompt-version` 选项自动包含 `c-v2`。
- `quote_order(..., preview_mode="upper_bound")` 与 `ToolBox(snapshot)` 的默认返回 **100% 不变**（`c-v1` 兼容）；`c-v2` 的 `ToolBox(snapshot, preview_mode="projected")` 只读当前 `ObservationSnapshot` + 公开策略 B 规则，不接触私有世界。
- `c-v1` 下不附加 `_turn_budget`，请求、工具返回与回放字节保持原样；`c-v2` 下每个工具返回（含错误）都有该字段，`next_turn_must_be_final_json` 仅在剩余 1 次时为 `true`。

### 延迟可观测性

- `eval_summary.json` 新增顶层 `latency`（同 `model_api.latency`）以及便于显示的 `total_latency_ms` / `mean_latency_ms` / `p95_latency_ms` / `max_latency_ms`：
  `count`、`total_ms`、`mean_ms`、`p50_ms`、`p95_ms`、`p99_ms`、`min_ms`、`max_ms`、`request_attempts`、`untimed_requests`、`coverage_rate`。
- `eval_results.csv` 新增 `c_latency_samples`、`c_latency_total_ms`、`c_latency_mean_ms`、`c_latency_p50_ms`、`c_latency_p95_ms`、`c_latency_p99_ms`、`c_latency_max_ms`。
- `eval_report.md` 第 6 节、`eval` 终端输出、`run` 的 agent block 与 Streamlit 批量评测页都会显示延迟汇总；分位数用 nearest-rank。`latency_ms=null` 的失败请求（timeout / api_error）单独记 `untimed_requests`，不混入分位数。
- 每条请求原有的 `latency_ms` 回放字段格式未改；单次运行 `run` 的 `summary.json` / `replay.jsonl` 结构未改（仍逐字节可复现）。

### 前后版本对比命令

```bash
# 用法（只读后处理，不调用模型；也支持 --before DIR --after DIR）
python -m economy compare runs/eval_retest_v1_live_c_v1 runs/eval_retest_v1_live_c_v2
python -m economy compare-evals BEFORE AFTER --json
python -m economy compare BEFORE AFTER --out runs/compare.md
```

按 `(scenario, seed, days)` 配对两份 `eval` 目录，校验 suite 与配对局集合一致，输出逐局 before/after 的 C−B 与 ΔC−B、C 净收益、请求数、回退天数，
以及 C−B 均值变化、改善/持平/变差局数、C 对 B 的胜/平/负和总请求/tokens。正 ΔC−B 表示 after 更有利；不一致的 suite 或局部集合直接报错（退出码 2），不硬比。
命令不会覆盖输入目录，样例只用来表示用法——**c-v2 的 `retest_v1` 真实复测尚未运行**。

### CI 与验收

- 新增 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)：Python 3.11 / 3.12 矩阵，`pip install -e ".[dev,ui]"` → `python -m pytest -q` → 一次离线 `run` + `inspect-diff` 冒烟；只读权限、无密钥、无 Live 调用。
- 本机验收：`.venv/bin/python -m pytest -q` → **312 passed**。`c-v1` 哈希、默认 `quote_order` 字段与 `examples/demo_*` 逐字节校验继续通过；
  `examples/eval_v1_mock` 仅因新增延迟列/字段而按同一代码重新生成（仍是 Mock，`is_real_model=false`）。

---

## 4. 目录结构

```
economy/
  config.py        公开规则：商品、保质期、上限、日历（D-02）
  models.py        公开数据合同：Announcement / ObservationSnapshot / OrderProposal / OrderResult / Strategy 协议
  world.py         私有世界：需求表、真实事件（策略不可见）
  engine.py        确定性引擎：唯一能写账本的组件；时序、FIFO、报废、守恒检查
  ordering.py      纯函数：订单校验、80 件上限、超预算按比例向下取整
  runner.py        运行一局、汇总指标
  reporting.py     daily.csv / replay.jsonl / summary.json / 控制台表格 / 回放查看
  cli.py           python -m economy run | replay | eval | inspect-diff | compare
  evaluation.py    M3 批量评测：全局请求预算、结果表 / 摘要 / 报告、产物密钥扫描
  compare_evals.py v0.5 前后版本对比（按 scenario/seed/days 配对的两份 eval 目录）
  inspect_diff.py  M3 单局逐日差异归因
  ui_data.py       M4 纯 Python 展示数据层（发现实验 / 模式标签 / 汇总 / 逐日详情；不依赖 streamlit）
  scenarios/       场景注册表 + 通用需求生成器 + demo 剧情（D-05）
                   + M3：steady / sudden_closure / retraction_overlap + suites.py（冻结种子集）
  strategies/      A、B、C(c_agent.py)、公告解析器、冻结经验表 —— 只依赖公开模块
  tools/           M2 只读工具 forecast_sales / quote_order + 工具定义与分发
  llm/             M2 模型适配器：mock（离线）、live（urllib）、记录包装、密钥清洗
  agent_report.py  M2 智能体运行汇总（请求数/tokens/回退统计）+ v0.5 latency_stats
app.py             M4 单页 Streamlit 只读回放页（`streamlit run app.py`）
examples/          M4 脱敏离线回放样本（mock，纳入仓库）+ examples/README.md
tests/             pytest 用例（M1 + M2 + M3 + M4 + v0.5 c-v2/延迟/compare/CI）
docs/
  Agent_Economy_Lab_v0.1.md  规划（已有）
  DECISIONS.md               工程决策记录（已含 v0.5 与真实 c-v1 基线）
  DEMO_SCRIPT.md             M4 两分钟面试演示提纲
REPORT.md          实验报告（第 7 节为真实 c-v1 基线；c-v2 复测仍未运行）
README.md          本文件
pyproject.toml     核心依赖仅 pydantic；dev = pytest；ui = streamlit
.env.example       Live 模式环境变量模板（无真实密钥）
run_live.sh        本地 Live 运行辅助脚本（交互式写入被 .gitignore 忽略的 .env；脚本本身不含密钥）
runs/              本地实验输出（被 .gitignore 忽略；页面会自动发现）
.github/workflows/ci.yml  GitHub Actions：3.11/3.12 原生 pytest + 离线 CLI 冒烟
```

## 5. 防未来信息泄漏的设计

1. 引擎持有完整世界；策略只收到 `ObservationSnapshot`（冻结 Pydantic 模型 + `extra="forbid"`），且拿到的是**深拷贝**，涂改它不会影响引擎或回放记录。
2. 快照只含：现金、库存批次、`published_day ≤ 今天` 的公告、第 1…今天−1 天的销量与售罄标志。缺货量留在评测端。
3. 需求在建局时一次性生成且不可变；每个 `(seed, day, sku)` 独立随机流，改动某天不会挪动其他天的随机数。
4. 反事实测试：保持第 ≤ t 天不变，改写 ≥ t 天的需求并替换 t 天之后发布的公告（含伪造新事件与撤回），断言第 ≤ t 天的快照、A/B 订单（含 `trace`）与已发生结果逐字段相同。

## 6. 合成数据与实现的局限（务必了解）

- **全部合成**：泊松需求、手写公告、人为设定的倍率，不代表任何真实商店；单店、单场景、单种子的结果**不能**说明哪个策略更好（规划要求先固定演示种子，再在 M3 用 3 类场景 × 各 3 个新种子对比）。
- **A/B 是朴素启发式**：基线用“售出量”而非“需求量”，缺货日会被**截断低估**（销量 ≤ 库存），长期会让订货量偏低；B 的经验表与生成器真实倍率故意不一致。没有安全库存、没有按星期调整。
- **B 的解析器很窄**：只认阿拉伯数字日期；不理解“延期/改期”；没有 `retracts_id` 的“取消”文字无法撤销任何事件；“食堂”不区分具体食堂；撤回是终局的（不支持“撤回后再恢复”）。
- 经验系数用 `Fraction` 精确计算；需求抽样用浮点 `exp`（极小概率在不同平台末位不同，从而影响个别抽样；同一平台、同一 Python 下严格可复现）。
- 规划与决策记录未规定、由实现自行选择的细节主要有：今日预计销量取 `ceil`；缩减后剩余零头现金不再二次花掉；全 0 订单仍占用“当日唯一一单”名额（A/B 不会产生）；`sold_out` 定义为“当日售后货架为空”。

## 7. 后续（v0.5 之后）

唯一尚未执行的是 `retest_v1`（种子 201/202/203）的 c-v1 / c-v2 **真实 Live 复测**；本轮按要求没有发起任何真实联网 API 调用。
复测后请用 `python -m economy compare <before_dir> <after_dir>` 对照并据实回填 `REPORT.md` 第 7.5 节与 `docs/DECISIONS.md`；不写“显著提升”。项目功能到 v0.5 为止，不再扩功能。
