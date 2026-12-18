# Agent Economy Lab

[![CI](https://github.com/Guokai-Liu/agent-economy-lab/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Guokai-Liu/agent-economy-lab/actions/workflows/ci.yml)
[实验报告](REPORT.md) · [两分钟回放](docs/DEMO_SCRIPT.md) · [命令与技术参考](docs/GUIDE.md)

**一个能调用工具的 LLM Agent，能比规则策略更会补货吗？**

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

**配对复测** · 在另一组需求序列上，让同一个模型分别运行两个版本。下表是每局 Agent 相对 B 的净收益差，正数表示 Agent 收益更高。

| 场景（均为 seed 201） | c-v1 − B | c-v2 − B | 版本间变化 |
|---|---:|---:|---:|
| 日常经营 | −¥140 | +¥224 | +¥364 |
| 食堂临时停业 | −¥258 | +¥133 | +¥391 |
| 公告撤回与事件重叠 | −¥201 | +¥153 | +¥354 |
| **每局平均** | **−¥199.67** | **+¥170.00** | **+¥369.67** |

三局合计，回退从 7/87 个决策日降至 0/87，缺货从 1,072 件降至 477 件。也有代价：饭团缺货增加了 38 件，模型多用了 46,639 个 token。[查看分商品表现、延迟与请求量](REPORT.md#paired)

> 使用 `deepseek-v4.1-flash-1214` 实际调用模型，经营数据全部合成。复测只跑了 `retest_v1` 的 3/9 局，每个版本每局运行一次。多项改动同时生效，无法单独归因，也不能据此推断真实门店收益。公开仓库提供报告和 Mock 样例，未包含 Live 原始日志。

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

在侧栏选择 `examples` → `demo_seed42_days10_fault`。第 2 天可以看到一次成功纠错，第 4 天可以看到规则策略接管。页面只读取已有回放。[跟着演示操作](docs/DEMO_SCRIPT.md)

**只用终端**也能核对一笔账。停止页面后，在同一环境里运行：

```bash
python -m economy inspect-diff examples/demo_seed42_days30_mock --base A --target B --top 2
```

预期看到 B 比 A 多收入 ¥176、多采购 ¥138，净收益多 ¥38。这个离线样例中的 Mock Agent 模仿 B，适合检查执行流程，不能用来验证上面的模型成绩。

## 从代码追踪一张订单

1. [仿真引擎](economy/engine.py) 生成决策时可见的快照。策略只能看到已发布的公告和截至昨天的销量。[未来信息泄漏测试](tests/test_agent_leakage.py)检查修改未来事件是否会改变当前请求。
2. [Agent](economy/strategies/c_agent.py) 调用 [销量预测](economy/tools/forecast.py) 和 [订单试算](economy/tools/quote.py)。工具只读，只有引擎能执行订单、更新库存和现金。
3. [评测器](economy/evaluation.py) 保存逐局结果。[逐日归因](economy/inspect_diff.py)定位策略分歧，[版本对比](economy/compare_evals.py)按场景、种子和天数配对。

运行 `python -m pytest -q` 检查本地环境。[CI](.github/workflows/ci.yml) 在 Python 3.11 和 3.12 上执行测试与离线命令行演练，不调用在线模型。

设计灵感来自 [Project Vend](https://www.anthropic.com/research/project-vend-1) 和 [Vending-Bench 2](https://andonlabs.com/evals/vending-bench-2)。本项目独立设计了校园场景与评测规则。
