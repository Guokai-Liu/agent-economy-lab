# 无参考订单对照：`c-v2-no-ref`

`--prompt-version c-v2-no-ref` 用来检查模型对规则建议的依赖程度。在同样的
projected 库存预览、轮次提示、工具、校验/纠错/回退下，**不把策略 B 的参考订单给模型**，
只保留模型自己可观察到的公开经营信号。`run` 与 `eval` 的 `--prompt-version` 都可以选择它，
所选版本标识会写入 summary / CSV / replay，`compare` 可直接配对。

默认仍是 `c-v1`。`c-v1`、`c-v2` 的系统提示、工具声明、默认行为、脚本化结果和冻结情景均未改动。

## 模型实际看到什么

| 项目 | c-v2 | c-v2-no-ref |
|---|---|---|
| 系统提示 | 原有 c-v2 文本 | 用公开字段说明替换参考订单提示 |
| `forecast_sales` 结果 | 含 `reference_order`（B 的推荐数量、成本、逐 SKU 最终值） | **没有 `reference_order`**；`per_sku` 保留近 7 日销量、售罄、库存批次、公告效应/乘数，并给出 `expected_sales_today` 与 `projected_leftover_after_today_sales` |
| `quote_order` | projected 试算，输入由调用方自己给出 | 同一 projected 试算；预览仍是调用方自己输入的订单，不是推荐订单 |
| 工具声明 | 原样 | 只有 `forecast_sales` 的描述去掉参考订货量说明，工具名/参数/`quote_order` 声明不变 |
| 轮次提示、校验、纠错、回退 | 原有逻辑 | 同一逻辑（`_turn_budget`、3 次/日、至多 1 次纠错、失败回退 B） |

`projected_leftover_after_today_sales` 与旧版 `reference_order.per_sku.projected_leftover`
使用同一份公开规则口径（可见历史/公告乘数 + FIFO + 今晚到期），因此不是新增的未来答案，
也不是仅凭答案才能算出的量。仍保留 `announcement_hints` 中的公开经验倍率表。

离线 Mock 的 valid 路径在 `reference_order` 缺失时不再读取它：它只根据
`forecast_sales` 返回的 `baseline_used_by_rules`、目标日乘数、`projected_leftover_after_today_sales`
以及用户消息中的现金、单品上限、进价，确定性地算出“期望目标 - 预计结转”的订货量并做预算缩放；
随后仍按 forecast → quote → final 多轮调用。它不读未来数据、不调用策略 B 求订单，也不靠回退。
因为用的是公开规则的同口径计算，valid Mock 的订货量常会与 B 相同：这是脚本的设定，
**不是真实模型能力的证据**。fault 配置仍按原计划注入故障并保留回退。

## 直接可复制的离线命令

请先按[首页](../README.md#本地体验)安装依赖并激活环境。以下命令在仓库根目录运行，仅使用离线 Mock。重复运行时请更换输出目录。

```bash
python -m economy run --scenario steady --seed 101 --days 10 \
  --strategies A B C --agent-mode mock --prompt-version c-v2-no-ref \
  --out-dir runs/check-no-ref/run

python -m economy replay \
  runs/check-no-ref/run/steady_seed101_days10 --days 1 3

python -m economy eval --suite eval_v1 --scenarios steady --seeds 101 --days 10 \
  --agent-mode mock --prompt-version c-v2 --run-tag c-v2-mock \
  --out-dir runs/check-no-ref/eval-cv2

python -m economy eval --suite eval_v1 --scenarios steady --seeds 101 --days 10 \
  --agent-mode mock --prompt-version c-v2-no-ref --run-tag c-v2-no-ref-mock \
  --out-dir runs/check-no-ref/eval-cv2-no-ref

python -m economy compare \
  runs/check-no-ref/eval-cv2 runs/check-no-ref/eval-cv2-no-ref
```

预期：`run` 的 summary 中 `agent.C.prompt_version` 为 `c-v2-no-ref` 且 valid Mock 的
`fallback_days` 为 0；replay 的 forecast 工具摘要显示“公开预计结转”，没有参考订货量；
两次 eval 的 summary 分别记录 `c-v2` / `c-v2-no-ref`；compare 顶部两行分别打印这两个
`prompt_version`。上面故意使用自定义子集（不是完整冻结评测集，输出会标注
`自定义子集, 非完整冻结评测集`），只是快速核对管线。

## 怎样解释对照结果

这项对照检验直接提供建议订单的影响。工具说明、提示文字和结果结构随之调整，不能把差异单独归因于某个 JSON 字段。无参考模式仍然收到销量基线和公告倍率。Mock 读取的基线经过四位小数舍入，B 使用分数运算，在取整边界上两者可能不同。

- **这是离线管线验证，不是成绩。** 没有执行任何真实模型/API 调用；Mock 的确定性规则、
  回退 B 和预算缩放都是脚本。不要把 C−B 差值、请求数或 tokens 当成模型会做题的证据。
- `c-v2` 与 `c-v2-no-ref` 在同一 `scenario/seed/days`、同一 World、同一预算/工具/回退下配对，
  主要差别是**模型是否看得到 B 的参考订单**；`compare` 的逐局差是配对差，不是显著性检验。
  两边若用 Mock，valid 的 Mock 决策实现因无 `reference_order` 而改为公开字段自算，
  所以 Mock 之间的差值不能解释为“去掉参考订单对真实模型的影响”；真实模型对照才需要
  另设调用预算，本仓库不在此文档中提供或伪造这类结果。
- 新版本仍看得到公开的公告经验倍率、历史销量与 projected 结转；去掉的是**直接答案**
  （B 推荐数量/成本/最终数量），不是所有先验。
- 回退 B 仍是兜底：超时、API 错误、无法修复的格式/业务校验失败或预算耗尽时，
  C 的订单就是 B 的订单并计入 C 的最终成绩。因此即使 `c-v2-no-ref` 在 live 中表现好，
  也要同时报告 `fallback_days` / `fallback_rate`，并把“非回退日”的能力与“回退日”分开看；
  回退可能掩盖模型无法自主决策。valid Mock 的 0 回退只证明这条路径不需要由 B 的参考订单驱动。
- 旧版不受影响：`c-v1`（默认）与 `c-v2` 的提示 hash、工具声明、reference_order 输出和
  既有 Mock 结果保持不变；新字段只出现在 `c-v2-no-ref` 的工具结果里。
