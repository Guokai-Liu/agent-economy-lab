# Agent Economy Lab

[![CI](https://github.com/Guokai-Liu/agent-economy-lab/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Guokai-Liu/agent-economy-lab/actions/workflows/ci.yml)
[实验报告](REPORT.md) · [V2 供应链工作台](docs/V2_WORKBENCH.md) · [三分钟演示](docs/V2_DEMO_SCRIPT.md) · [两分钟回放](docs/DEMO_SCRIPT.md) · [无参考订单对照](docs/NO_REFERENCE.md) · [命令与技术参考](docs/GUIDE.md)

## 新增：智能补货与供应链决策工作台（V2.0–V2.2）

原来的 `app.py` 继续作为只读回放查看器；另加一个面向需求计划员、采购员、仓管和业务分析人员的中文离线工作台，用合成数据串起
**经营概览 → 补货决策 → 模拟采购 → 分批收货 → 异常跟踪 → 分析助手**：

```bash
python -m streamlit run supply_app.py
```

- **经营概览**：按运行 / 策略 / 商品 / 日期筛选，查看缺货率、报废率、毛利、库存周转、预测误差，逐局下钻当天库存与下单，整局净收益单独列示。
- **补货决策**：并列固定量、A、B、SES、SES+安全库存、C Mock 六种策略；逐 SKU 对照预测、预计结转、缓冲、再订货点、上限与资金裁剪。
- **采购与收货**：从可见仿真快照新建独立沙盒，确认模拟采购单，登记分批到货，重复提交幂等，超收拒绝，保留到期/逾期补齐历史。
- **分析助手**：离线确定性规则路由（不是大模型），白名单只读查询，返回筛选、对照期、数字、明细来源、观察、建议与限制；可下载动态库存周报。
- **数据导入与检查**：CSV 与真正的 `.xlsx` 工作簿模板、正常样例、含错样例；逐行校验、错误表下载、原子入账、业务键重导幂等。

首次启动自动载入确定性合成示例（SQLite 在 `.supply_data/workbench.sqlite3`）；侧栏可重置，采购页可从同一快照重复新建独立副本。
模板在 `templates/v2/`，V2 开发配对结果在 `examples/v2_supply/`，表关系/指标字典/验收命令见 [V2 工作台文档](docs/V2_WORKBENCH.md)，
三分钟演示步骤见 [V2 演示脚本](docs/V2_DEMO_SCRIPT.md)。整个 V2 流程离线、零模型调用、零外发。

**一个能调用工具的 LLM Agent，能比规则策略更会补货吗？**

第一次跑完 9 局，Agent 全部输给了规则策略。沿着一张订单回查，发现它把“最多能剩多少”理解成了“明早预计剩多少”。调整库存预览和交单提示后，在另 3 局同种子配对中，新版相对旧版平均每局多赚 **369.67 模拟元**。两版都能看到规则策略的建议订单，因此还需要检验它对建议的依赖程度。

![同一批三局历史复测，旧版相对规则分别为负140、负258、负201，新版为正224、正133、正153](docs/results/paired.svg)

[复算图表](docs/results/) · [从第一天的少订追到次日缺货](REPORT.md#failure) · [本地体验](#本地体验)

## 经营规则

在一家模拟的校园便利店里，每天早上要为明天订饭团、面包和水。下单时还不知道今天能卖多少，饭团当晚就会过期，学校也可能临时撤回公告。三种策略在相同的需求和公告序列下各经营 30 天，比较净收益、缺货与报废。

| 策略 | 怎么决定明天订多少 |
|---|---|
| A · 历史规则 | 从过去的销量估计需求 |
| B · 公告规则 | 在 A 的基础上，根据已发布的校园公告调整预估 |
| C · 工具型 Agent | 读取经营快照，调用销量预测和订单试算工具，提交结构化订单。校验失败时可纠错一次，仍失败则回退到 B |

## 一次少订货，如何追到工具返回值

在主评测最差的一局里，第一天早上还有 **15 个面包、25 瓶水**。工具给出了一个有条件的上限：如果今天一件都卖不出去，这些库存能留到明天。Agent 把上限当成了明早的预计余货。

| 同一局的决策与后果 | 公告规则 B | Agent c-v1 |
|---|---:|---:|
| 第 1 天订货量（饭团 / 面包 / 水） | 20 / 15 / 25 | 20 / 0 / 0 |
| 第 2 天相对 B 的缺货量 | 基准 | 多 36 件 |
| 30 天净收益 | ¥2,775 | ¥2,304 |

第二天，Agent 比 B 少收入 ¥132，又多花 ¥25 补货，当天净现金流相差 ¥157。[逐日复盘](REPORT.md#failure)区分了这一天的损失与整局的 ¥471 差距。

新版 `c-v2` 让 [订单试算工具](economy/tools/quote.py) 先扣除预计销量和当晚到期的库存，再展示预计结转量。它还在[工具响应](economy/strategies/c_agent.py)中提示剩余请求次数，让模型知道何时必须交单。旧版 9 局中的 27 次回退都发生在请求次数用尽时。

## 模型评测

**主评测** · `eval_v1` 的 9 局中，`c-v1` 全部落后于 B，平均每局少赚 ¥236.44。这批数据用于分析失败。

**配对复测** · 上图使用 `retest_v1` 的同一批 3 局。相对 B 的每局平均净收益差从 −¥199.67 变成 +¥170.00。计算改进幅度时只使用这三对结果，主评测的 9 局不参与配对。

三局合计，回退从 7/87 个决策日降至 0/87，缺货从 1,072 件降至 477 件。也有代价：饭团缺货增加了 38 件，模型多用了 46,639 个 token。[查看分商品表现、延迟与请求量](REPORT.md#paired)

> 使用 `deepseek-v4.1-flash-1214` 实际调用模型，经营数据全部合成。复测只跑了 `retest_v1` 的 3/9 局，每个版本每局运行一次。多项改动同时生效，无法单独归因，也不能据此推断真实门店收益。公开仓库提供报告和 Mock 样例，未包含 Live 原始日志。

## 隐藏建议订单后，Agent 还能自己下单吗？

`c-v1` 和 `c-v2` 的预测工具会给出 B 的参考订单。新增的 [`c-v2-no-ref`](docs/NO_REFERENCE.md) 隐藏这张订单，保留历史销量、公告倍率和预计结转量。Agent 依旧能试算自己提出的订单，校验失败仍按原规则纠错或回退到 B。

**当前只验证了离线流程。** Mock 根据可见信息计算订货量，在上述三个场景中与 B 打平，87 个决策日均未回退。这个结果说明脚本可从保留的信号重建相同决策，真实模型能否做到仍未知。

## 本地体验

使用 Python 3.11+。以下命令适用于 macOS / Linux，安装后可离线运行，无需 API 密钥。

```bash
git clone https://github.com/Guokai-Liu/agent-economy-lab.git
cd agent-economy-lab
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev,ui]"
python -m streamlit run app.py
```

默认打开第 8 天。食堂即将停业，B 比 A 多订 6 个饭团和 4 个面包。次日多卖了 4 个面包，额外订的 6 个饭团全部报废。侧栏切换日期或策略，即可核对每种商品的订单、销售与损耗。

![离线回放的第 8 至 9 天，B 比 A 少缺货 4 件，多报废 6 件](docs/replay.png)

在侧栏选择 `examples` → `demo_seed42_days10_fault`。第 2 天可以看到一次成功纠错，第 4 天可以看到规则策略接管。页面只读取已有回放。[跟着演示操作](docs/DEMO_SCRIPT.md)

**只用终端**也能核对一笔账。停止页面后，在同一环境里运行：

```bash
python -m economy inspect-diff examples/demo_seed42_days30_mock --base A --target B --top 2
```

预期看到 B 比 A 多收入 ¥176、多采购 ¥138，净收益多 ¥38。这个离线样例中的 Mock Agent 模仿 B，适合检查执行流程，不能用来验证上面的模型成绩。

<details>
<summary>用 Mock 对比有、无参考订单两种模式</summary>

在仓库根目录运行。产物写入本地 `runs/`，再次运行时请选用新的输出目录。

```bash
python -m economy eval --suite retest_v1 --seeds 201 --agent-mode mock --prompt-version c-v2 --out-dir runs/with-ref
python -m economy eval --suite retest_v1 --seeds 201 --agent-mode mock --prompt-version c-v2-no-ref --out-dir runs/no-ref
python -m economy compare runs/with-ref runs/no-ref
```

两组各运行 3 局、261 次模拟请求。比较输出包含每局净收益差、回退天数和请求数。只复算历史报告则运行 `python docs/results/reproduce.py`，无需安装依赖。

</details>

## 从代码追踪一张订单

1. [仿真引擎](economy/engine.py) 生成决策时可见的快照。策略只能看到已发布的公告和截至昨天的销量。[未来信息泄漏测试](tests/test_agent_leakage.py)检查修改未来事件是否会改变当前请求。
2. [Agent](economy/strategies/c_agent.py) 调用 [销量预测](economy/tools/forecast.py) 和 [订单试算](economy/tools/quote.py)。工具只读，只有引擎能执行订单、更新库存和现金。
3. [评测器](economy/evaluation.py) 保存逐局结果。[逐日归因](economy/inspect_diff.py)定位策略分歧，[版本对比](economy/compare_evals.py)按场景、种子和天数配对。

运行 `python -m pytest -q` 检查本地环境。[CI](.github/workflows/ci.yml) 在 Python 3.11 和 3.12 上执行测试与离线命令行演练，不调用在线模型。

设计灵感来自 [Project Vend](https://www.anthropic.com/research/project-vend-1) 和 [Vending-Bench 2](https://andonlabs.com/evals/vending-bench-2)。本项目独立设计了校园场景与评测规则。
