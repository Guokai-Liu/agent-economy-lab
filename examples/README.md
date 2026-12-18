# examples/ · 脱敏的离线回放样本

这些目录**纳入仓库**，让没有 API Key 的访客零配置就能回放（`streamlit run app.py` 会自动发现它们）。
它们都是**确定性离线模拟**的真实输出——`agent_mode=mock`、`is_real_model=false`——**不是任何真实模型的成绩**；全部为合成数据。

| 目录 | 内容 | 生成命令（在仓库根目录） | 看什么 |
|---|---|---|---|
| `demo_seed42_days30_mock/` | 演示场景 30 天，A / B / C(mock valid) | `python -m economy run --seed 42 --days 30 --strategies A B C --out-dir <tmp>`，再把 `demo_seed42_days30/` 里的三个文件放进这里 | 第 7–10 天：公告发布 ≠ 生效；第 9 天撤回运动会、保留食堂停业；A 与 B 的逐笔订单差异 |
| `demo_seed42_days10_fault/` | 演示场景 10 天，B / C(mock **fault**) | `python -m economy run --seed 42 --days 10 --strategies B C --mock-profile fault --out-dir <tmp>`，同上 | 第 2 天：违规订单 → 全部原因返给模型 → 一次纠错修复；第 3–9 天：6 类故障安全回退到 B |
| `eval_v1_mock/` | 冻结主评测集 `eval_v1`（3 情景 × 种子 101/102/103 = 9 局）的离线评测（v0.5 起含延迟汇总列/字段） | `python -m economy eval --out-dir examples/eval_v1_mock` | 全量明细（含不赢的局）、按情景统计、最差一局与逐日分歧 |

单局目录含 `daily.csv` / `replay.jsonl` / `summary.json`；评测目录另含 `eval_results.csv` / `eval_summary.json` / `eval_report.md` 与 `episodes/<情景>_seed<种子>_days30/`（每局同样三个文件）。

## 回放方式

```bash
streamlit run app.py                                              # 网页：左侧选择实验与日期
python -m economy replay examples/demo_seed42_days30_mock --days 8 10      # 终端：第 8–10 天
python -m economy replay examples/demo_seed42_days10_fault --days 2 4 --strategies C
python -m economy inspect-diff examples/demo_seed42_days30_mock --base A --target B --top 3
```

## 约定

- **逐字节可复现**：文件没有时间戳；`tests/test_ui_data.py` 会重新生成这三组并与此处逐字节比对，不一致则测试失败。`eval_summary.json` / `eval_report.md` 里的路径已写成相对仓库根目录。
- **零密钥**：同一测试扫描目录下所有文本，不得出现 `sk-…`、`Bearer …`、`*_API_KEY=…` 或绝对用户路径形态的内容，并要求所有 JSON / JSONL / CSV 可完整解析。
- **Mock 下 C = B**：离线 Mock 只复现 B 的参考订货量（或在 fault 配置下按计划注入故障后回退到 B），所以这里的 `C−B` 恒为 0，只证明管线、校验与回退可用。
- **不要手改**：若规则或情景变了，请用上面的命令重新生成，而不是编辑文件。你自己跑出的真实结果请放在被忽略的 `runs/` 下，页面同样会发现；是否挑选脱敏后放进 `examples/` 由你决定。
