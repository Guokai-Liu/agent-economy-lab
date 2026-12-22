"""Small offline CLI for V2 evidence generation and read-only checks.

Run from the repository root with the provided Python environment:
    python -m supply.cli seed-demo --db runtime/ael_v22.sqlite3 --force
    python -m supply.cli build-examples --out examples/v2_supply --templates templates/v2
    python -m supply.cli sql-handcalc --db runtime/ael_v22.sqlite3
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from supply.analytics import imported_as_of_day, imported_handcalc, imported_overview
from supply.artifacts import write_artifacts
from supply.db import connect, table_counts
from supply.demo import init_demo_database
from supply.experiments import run_v2_development


def _cmd_seed(args: argparse.Namespace) -> int:
    result = init_demo_database(args.db, force=args.force)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_build_examples(args: argparse.Namespace) -> int:
    bundles = run_v2_development(
        progress=lambda m: print(m, flush=True) if args.verbose else None
    )
    files = write_artifacts(args.out, bundles, templates_dir=args.templates, review_path=args.review)
    print(json.dumps(files, ensure_ascii=False, indent=2))
    return 0


def _cmd_sql_handcalc(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    try:
        row = imported_handcalc(conn)
        if not row:
            print("没有找到饭团第2天的库存流水：请先 seed-demo 或导入正常样例")
            return 2
        print(json.dumps(row, ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


def _cmd_status(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    try:
        counts = table_counts(conn)
        out = {
            "counts": counts, "imported_as_of_day": imported_as_of_day(conn),
            "handcalc_onigiri_day2": imported_handcalc(conn),
            "imported_overview": {
                k: v for k, v in imported_overview(conn).items()
                if k in ("counts", "as_of_day", "reconciliation_failures")
            },
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m supply.cli", description="V2.0-V2.2 离线供应链工作台工具")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed-demo", help="初始化/重置确定性合成演示数据库")
    s.add_argument("--db", default=".supply_data/workbench.sqlite3")
    s.add_argument("--force", action="store_true", help="清空本数据库并重新载入演示数据")
    s.set_defaults(func=_cmd_seed)

    b = sub.add_parser("build-examples", help="复跑 V2.1 六策略配对并写出 CSV/Excel 与导入模板")
    b.add_argument("--out", default="examples/v2_supply")
    b.add_argument("--templates", default="templates/v2")
    b.add_argument("--review", default="docs/v2_supply_review.xlsx",
                   help="真实 Excel 复核工作簿路径（不放 examples，避免二进制混入示例文本目录）")
    b.add_argument("--verbose", action="store_true")
    b.set_defaults(func=_cmd_build_examples)

    h = sub.add_parser("sql-handcalc", help="用 SQLite 独立复算饭团第2天库存等式")
    h.add_argument("--db", default=".supply_data/workbench.sqlite3")
    h.set_defaults(func=_cmd_sql_handcalc)

    st = sub.add_parser("status", help="打印数据表计数与库存手算结果（只读）")
    st.add_argument("--db", default=".supply_data/workbench.sqlite3")
    st.set_defaults(func=_cmd_status)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
