"""Recompute historical summaries and render the paired comparison. Standard library only."""

import csv
from pathlib import Path
from statistics import mean

HERE = Path(__file__).resolve().parent
SCENARIOS = {
    "steady": "日常经营",
    "sudden_closure": "食堂临时停业",
    "retraction_overlap": "公告撤回与事件重叠",
}


def read(suite, seeds):
    with (HERE / f"{suite}.csv").open(encoding="utf-8", newline="") as stream:
        rows = [
            {k: v if k == "scenario" else int(v) for k, v in r.items()}
            for r in csv.DictReader(stream)
        ]
    pairs = [(r["scenario"], r["seed"]) for r in rows]
    if sorted(pairs) != sorted((s, n) for s in SCENARIOS for n in seeds):
        raise ValueError(f"Missing, duplicate or unexpected episode in {suite}")
    return rows


def chart(rows):
    parts = ['''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 368" role="img">
<title>三局配对复测中，c-v1 相对 B 均为负，c-v2 相对 B 均为正</title>
<rect width="1000" height="368" rx="16" fill="#f4f8f7"/>
<g font-family="system-ui, sans-serif" fill="#14343b">
<text x="34" y="44" font-size="24" font-weight="700">Agent 相对公告规则 B 的净收益差</text>
<text x="34" y="75" font-size="16" fill="#506671">合成经营 · 每局 30 天 · 同一场景与种子配对 · 单位为模拟元</text>
<g font-size="17" font-weight="600" text-anchor="middle">
<text x="354" y="115" fill="#a34528">c-v1</text>
<text x="535" y="115">B = 0</text>
<text x="704" y="115" fill="#087263">c-v2</text>
<text x="922" y="115">版本变化</text></g>
<path d="M535 126V298" stroke="#829898" stroke-width="2"/>
<g font-size="18">''']
    for i, r in enumerate(rows):
        y = 153 + i * 57
        v1 = r["c_v1_yuan"] - r["b_yuan"]
        v2 = r["c_v2_yuan"] - r["b_yuan"]
        parts.append(f'<text x="34" y="{y + 6}">{SCENARIOS[r["scenario"]]}</text>')
        for delta, color, offset in [(v1, "#b85131", -7), (v2, "#087969", 7)]:
            end = 535 + delta
            anchor, dx = ("end", -10) if delta < 0 else ("start", 10)
            parts.append(f'<path d="M535 {y+offset}H{end}" stroke="{color}" stroke-width="13"/>')
            parts.append(f'<text x="{end+dx}" y="{y+offset+6}" text-anchor="{anchor}" '
                         f'fill="{color}" font-weight="600">{delta:+}</text>')
        parts.append(f'<text x="922" y="{y+6}" text-anchor="middle" font-weight="700">{v2-v1:+}</text>')
    parts.append('''</g>
<path d="M34 310H966" stroke="#ccdcd9"/>
<text x="34" y="343" font-size="16" fill="#506671">retest_v1 · 仅 seed 201 · 每个版本每局运行一次 · 历史结果含规则回退</text>
</g></svg>''')
    (HERE / "paired.svg").write_text("\n".join(parts) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main = read("eval_v1", [101, 102, 103])
    paired = read("retest_v1", [201])
    for suite, rows, versions in [("eval_v1", main, ["c_v1"]), ("retest_v1", paired, ["c_v1", "c_v2"])]:
        for version in versions:
            diff = [r[version + "_yuan"] - r["b_yuan"] for r in rows]
            fallback = sum(r[version + "_fallback_days"] for r in rows)
            print(f"{suite} {version}  mean(C-B)={mean(diff):+.2f}  wins={sum(x>0 for x in diff)}/{len(rows)}"
                  f"  fallback={fallback}/{29*len(rows)}")
    changes = [r["c_v2_yuan"] - r["c_v1_yuan"] for r in paired]
    print(f"Paired change  mean={mean(changes):+.2f}  sum={sum(changes):+}")
    chart(paired)
