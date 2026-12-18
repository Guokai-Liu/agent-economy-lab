# Agent Economy Lab — 工程决策记录（DECISIONS）

本文档记录项目推进过程中的关键设计取舍、边界冻结与后续验收结论。所有数据与实验结果必须来自真实运行，不得预填或编造。

---

## 一、M1 开工前冻结的 5 项环境与策略口径

| 编号 | 决策点 | 冻结方案 | 为什么这么选（设计依据） |
|---|---|---|---|
| D-01 | 公告对策略 B/C 的公开字段边界 | 公开 `Announcement` 仅包含 `id`、`published_day`、`title`、`body`（以及可选的 `retracts_id` 引用号）；事件类型、真实生效日区间、真实倍率严禁进入策略可见快照，留在生成器私有状态中 | 防止策略 B 绕过文本解析直接读取结构化“标准答案”，保证后续 B（规则解析）与 C（大模型理解）对比实验的有效性 |
| D-02 | 日历与周末定义 | 第 1 天固定为周一（第 6/7、13/14、20/21、27/28 天为周末，需求均值乘 `0.8`）；第 8–10 天正好落在周一至周三。策略 A/B 的基线均按纯历史 7 日均销计算，不做周末系数修正 | 避免日期与周末语义含糊；同时保持 A/B 作为朴素规则基线的可解释性与透明度 |
| D-03 | 策略 B 余货估算与多事件叠加 | B 估算“今日预计销量”和“明日目标量”时，均应用对应日期的已生效公告经验系数；多事件同时作用于同一商品同一天时，倍率采用**相乘**（如生成器 `1.5 × 1.2 = 1.8`，B 经验表 `1.3 × 1.1 = 1.43`） | 避免第 9→10 天食堂停业期间，因用平销扣今日库存导致面包余货高估；相乘规则清晰且便于在配置与 README 中显式说明 |
| D-04 | 第 30 天期末剩货 vs 中途过期报废 | `expired_units` 仅统计保质期到期导致的报废；第 30 天未到期但按零残值清算的库存单列 `terminal_inventory_units` 与 `terminal_inventory_cost`；模拟经营净收益严格等于 `期末现金 - 初始现金`，不二次扣减报废或期末货值 | 瓶装水保质期 30 天，第 30 天剩货并非腐败过期；同时采购成本已在下单扣款时计入现金流，单列可防止重复记账 |
| D-05 | 演示剧情与评测场景解耦 | CLI 从 M1 即支持 `--scenario demo`（默认，含第 7–10 天公告剧情），场景生成层预留扩展接口以承接 M3 的三类无调参评测情景 | 避免将手写演示剧情硬编码在核心引擎里，确保 M3 盲测可复用同一套仿真内核 |

---

## 二、核心架构边界（面向 M2–M4）

- **为什么要加策略 B（公告规则）**：只对比 A（仅历史销量）和 C（看公告的大模型）会混淆“多给信息”与“大模型推理”的贡献；B 与 C 共享完全相同的公告与经营快照，才能检验大模型本身是否值得调用。
- **为什么模型不能直接写账**：账本与库存状态只能由确定性仿真引擎修改，模型仅输出结构化采购提案并经白名单、整数范围、预算上限、单日单次与回退策略校验，防止幻觉数字破坏收支守恒。

---

## 三、开发与验收过程记录（随阶段实测追加）

- **M1 验收与修正记录（2026-12-17）**：
  - 本机环境通过 `uv` 在 `.venv` 中配置 Python 3.12.16（`pydantic 2.14.4`、`pytest 9.2.0`）。
  - 真实运行验证：`.venv/bin/python -m pytest -q` → **72 passed in 2.10s**；`.venv/bin/python -m economy run --seed 42 --days 30 --strategies A B` 与 `replay --days 8 10` 全部通过，守恒检查与 D-01～D-05 核验一致。
  - **审查拦截并修复 1 处 M2 隐患**：原 `economy/ordering.py` 在存在其他错误时跳过 `insufficient_cash` 校验（`if not reasons and cost > cash_cents`），会导致 M2 模型同时触发超单品上限与超预算时只看到前者、浪费唯一纠错机会；已改为在无未知 SKU/负数数量时同步上报全部违规原因，并补 `test_cap_and_budget_violations_are_both_reported_together`。
  - **M1 数据观察（供 M2 设计参考）**：`demo_seed42_days30` 中 A/B 均出现“截断需求单向塌缩”（周末低销拉低 7 日均销，工作日缺货截断销量导致均值难以回升），这是 M2 策略 C 结合 `sold_out` 标志发挥作用的重要切入点。
- **M2 验收、否决与故障回退记录（2026-12-17）**：
  - 本机实跑验收：`.venv/bin/python -m pytest -q` → **174 passed in 3.50s**；`--seed 42 --days 30 --strategies A B C`（mock valid）与 `--days 10 --strategies B C --mock-profile fault` 及 `replay` 全部通过；6 类注入故障（`api_error`、`invalid_json`、`max_turns_exceeded`、`schema_error`、`timeout`、`validation_failed_after_retry`）全部安全回退到策略 B，整局被拒订单数为 0、收支与库存守恒全部通过。
  - **审查拦截并修正 1 处对比公平性隐患**：原 `economy/strategies/c_agent.py` 的 `SYSTEM_PROMPT` 写了生成器私有参数“周末(需求均值x0.8)”，而策略 B 不使用周末修正，这会让 C 获得 B 没有的上帝先验；已改为仅告知日历周六/周日，并将 `x0.8`/`×0.8` 加入 `tests/test_agent_leakage.py` 私有词拦截测试。
  - **百炼（DashScope）+ DeepSeek 实测前兼容性加固**：`economy/llm/live.py` 支持 `LLM_BASE_URL` 既可填 `.../compatible-mode/v1` 也可填完整 `.../chat/completions`（避免重复拼接）；默认超时由 30s 提至 60s；确认响应自动丢弃 `reasoning_content` 且不向百炼发送 `strict: true` 或与 `tools` 冲突的 `response_format`。
  - *注：M2 当前仅完成 Mock 与离线传输层测试；真实百炼 Live 冒烟待用户本地配好 `.env` 后执行。*
- **M3 基建验收与真实模型评测计划（2026-12-17）**：
  - 本机实跑验收：`.venv/bin/python -m pytest -q` → **259 passed in 10.33s**（原 174 项 + 新增 85 项全绿）；`.venv/bin/python -m economy eval --out-dir runs/eval_eval_v1_mock` 完整跑完 `eval_v1` 9 局（3 类盲测情景 × 种子 101/102/103），`inspect-diff` 逐日净现金流差之和精确等于期末净收益差。
  - `c-v1` 提示词已通过 sha256 哈希锁死在 `tests/test_prompt_registry.py`，后续任何基于失败复盘的改进都必须注册新版本（如 `c-v2`）并在独立复测集 `retest_v1`（种子 201/202/203）上验证。
  - **后续执行（2026-12-18 完成）**：真实 `c-v1` `eval_v1` 9 局基线已保存于 `runs/eval_v1_live_c_v1/`，并已完成 `c-v2` 实现及 `retest_v1`（`seed=201`，3 局配对）独立真实复测（见下条记录）。
- **M4 展示与收尾验收（2026-12-17）**：
  - 本机 `.venv` 已安装 `streamlit 1.68.0`，实跑 `.venv/bin/python -m pytest -q` → **287 passed**（含 `streamlit.testing.v1.AppTest` 真实渲染 `app.py`）；并验证了切换 `eval_v1_mock`、点击“一键定位最差一局”、切换 `fault` 样本等完整交互链路无异常。
  - **审查顺手清理**：将 `app.py` 中的 `use_container_width=True` 统一替换为 Streamlit 新标准 `width="stretch"`，消除运行期弃用警告。
- **v0.5 最终收尾升级（2026-12-18）**：
  - **真实 c-v1 基线**：`runs/eval_v1_live_c_v1/`（`agent_mode=live`、`is_real_model=true`、`model_id=deepseek-v4.1-flash-1214`、`prompt_version=c-v1`、`eval_v1` 9 局）已保存并只读保留，未改动。C−B 九局全负（0 胜 9 负），合计 **−¥2,128**、均值 **−¥236.44**；`c_requests=783`、`fallback_days=27`，27 次回退全部为 `max_turns_exceeded`。
  - **根因归因（来自基线回放）**：87.5%（−¥1,863）来自把未扣当日预计销量的 `upper_bound` 在库预览当明早余货而系统性少订；12.5%（−¥265）来自 1 天保质期饭团过度超订（毛利 ¥2 < 报废亏 ¥3）；轮次无感知导致 24/27 次第 3 轮仍调 `quote_order`、3/27 次第 3 轮初稿违规无剩余轮次纠错，全部 27/27 次触发 `max_turns_exceeded`。
  - **c-v2（只新增版本，不动 c-v1）**：`PROMPT_VERSIONS["c-v2"]` 仅写公开规则与公开商品表事实，并用 sha256 锁定；`quote_order(..., preview_mode="projected")` 复用 `forecast_sales` 的公开 `projected_leftover`，返回 `projected_leftover_after_today_sales / incoming_tomorrow / projected_available_tomorrow`；`c-v2` 的 `ToolBox` 用 projected 模式，且每个工具返回附加 `_turn_budget`（used / max / remaining / next_turn_must_be_final_json）。`DEFAULT_PROMPT_VERSION` 仍为 `c-v1`；`c-v1` 的提示词 hash、默认 `quote_order` 字段、请求与回放保持逐字节不变。
  - **延迟可观测性**：`latency_stats()` 汇总每条请求的 `latency_ms`（nearest-rank p50/p95/p99、mean/min/max、total）；`eval_summary.json` 增 `latency` / `model_api.latency` 与顶层显示字段，`eval_results.csv` 增 `c_latency_*` 列，`eval_report.md` 第 6 节、`eval` 终端、`run` 的 agent block、Streamlit 批量评测页同步显示。`latency_ms=null` 的失败请求单列 `untimed_requests`，不混入分位数；单局 `summary.json` / `replay.jsonl` 的结构未改。
  - **前后版本对比**：新增只读 `python -m economy compare BEFORE AFTER`（别名 `compare-evals` / `eval-compare`，支持 `--json`、`--out`、`--before/--after`）：按 `(scenario, seed, days)` 配对、校验 suite 与配对集合，输出逐局 ΔC−B、均值变化、改善/持平/变差、C 对 B 胜平负、请求/回退/ token 变化；suite 或配对集合不一致时退出码 2。**未运行 c-v2 的 `retest_v1` 真实复测**。
  - **CI**：`.github/workflows/ci.yml` 用 Python 3.11/3.12 跑 `pip install -e ".[dev,ui]"` → `python -m pytest -q` → 离线 `run` + `inspect-diff` 冒烟；只读权限、无密钥、无 Live 调用。
  - **验收**：`.venv/bin/python -m pytest -q` → **312 passed**；`tests/test_ui_data.py` 的 `examples/` 逐字节校验通过（`examples/eval_v1_mock` 仅因新增延迟字段按同一代码重新生成；`demo_*` 未变）；未读取 `.env`、未推动远程。
- **独立复测集 `retest_v1` 真实配对验证（2026-12-18）**：
  - 先行 5 天冒烟（`demo seed=42`，`runs/live_smoke_v2`）：`c-v2` 净收益 ¥536 vs B ¥531（C−B +¥5，较 `c-v1` −¥43 提升 +¥48），回退率 0/4（0.00%）。
  - 独立复测配对（`retest_v1` 三类情景 × `seed=201`，共 3 局同序列配对，`runs/retest_v1_live_3ep_v1` vs `runs/retest_v1_live_3ep_v2`，模型 `deepseek-v4.1-flash-1214`，全部产物密钥扫描通过）：
    - `c-v1`：C−B 分别为 `-¥140 / -¥258 / -¥201`（均值 **−¥199.67**，0 胜 3 负），总未满足率 20.77%（1,072 件），总过期率 5.74%（饭团 249 件），回退 7/87（8.05%，全部 `max_turns_exceeded`），平均延迟 6,384.8ms（P50 3,994ms / P95 17,872ms）。
    - `c-v2`：C−B 分别为 **`+¥224 / +¥133 / +¥153`**（均值 **+¥170.00**，3 胜 0 负，配对均提升 **+¥369.67/局**、合计 +¥1,109），总未满足率降至 **9.24%**（477 件；瓶装水缺货 520→76 降 85.4%，面包缺货 340→151 降 55.6%），饭团报废降至 **160 件**（−35.7%），回退 **0/87（0.00%）**，平均延迟 4,753.4ms（P50 3,405ms / P95 14,040ms）。
    - 边界说明：本次为 3 局子集配对复测（`seed=201`，未跑 202/203），单模型单次运行，仅作探索性机制验证，不宣称统计显著。
