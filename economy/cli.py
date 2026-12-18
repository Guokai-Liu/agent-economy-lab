"""Command line entry:  python -m economy run | replay | eval | inspect-diff"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Mapping, Sequence

from economy import reporting
from economy.compare_evals import CompareError, compare_evaluations, render_compare
from economy.config import DEFAULT_RULES
from economy.evaluation import EVAL_DEFAULT_MAX_REQUESTS, EvalSettings, default_eval_out_dir, run_eval, scan_tree
from economy.inspect_diff import DEFAULT_TOP, DiffError, compute_diff, render_diff
from economy.llm import (
    ConfigError,
    collect_secrets,
    make_adapter,
    parse_fault_plan,
    redact,
)
from economy.llm.mock import FAULT_KINDS
from economy.money import fmt_yuan
from economy.runner import EpisodeResult, run_episode
from economy.scenarios import available_scenarios, build_scenario
from economy.scenarios.suites import available_suites, get_suite, seed_owner
from economy.strategies import available_strategies, make_strategy
from economy.strategies.c_agent import DEFAULT_MAX_REQUESTS, DEFAULT_PROMPT_VERSION, available_prompt_versions

DEFAULT_OUT_DIR = "runs"
OUTPUT_FILES = ("daily.csv", "replay.jsonl", "summary.json")


def run_dir_for(out_dir: str | Path, scenario: str, seed: int, days: int) -> Path:
    return Path(out_dir) / f"{scenario}_seed{seed}_days{days}"


def run_experiment(
    scenario: str,
    seed: int,
    days: int,
    strategies: Sequence[str],
    out_dir: str | Path = DEFAULT_OUT_DIR,
    *,
    adapter=None,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    request_timeout_s: float = 60.0,
    prompt_version: str = DEFAULT_PROMPT_VERSION,
) -> tuple[Path, list[EpisodeResult]]:
    """Build one immutable world, run every strategy from the same initial state,
    write daily CSV + replay JSONL + summary JSON.

    ``adapter`` / ``max_requests`` only matter for strategy C (default: offline mock)."""
    world = build_scenario(scenario, seed, days)
    episodes = []
    for name in strategies:
        if name == "C":
            strategy = make_strategy(
                "C", adapter=adapter, max_requests=max_requests,
                request_timeout_s=request_timeout_s, prompt_version=prompt_version,
            )
        else:
            strategy = make_strategy(name)
        episodes.append(run_episode(world, strategy, DEFAULT_RULES))
    target = run_dir_for(out_dir, scenario, seed, days)
    target.mkdir(parents=True, exist_ok=True)
    reporting.write_daily_csv(target / "daily.csv", world, episodes, DEFAULT_RULES)
    reporting.write_replay_jsonl(target / "replay.jsonl", world, episodes)
    reporting.write_summary_json(target / "summary.json", world, episodes)
    return target, episodes


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m economy",
        description="Agent Economy Lab - offline simulation, tool-using agent (c-v1/c-v2/c-v2-no-ref), evaluation, attribution and before/after comparison",
    )
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="simulate strategies on a scenario")
    r.add_argument("--scenario", default="demo", help=f"scenario name (default: demo; available: {', '.join(available_scenarios())})")
    r.add_argument("--seed", type=int, default=42)
    r.add_argument("--days", type=int, default=DEFAULT_RULES.default_horizon_days)
    r.add_argument("--strategies", nargs="+", default=["A", "B"], help="e.g. A B C (C = tool-using agent)")
    r.add_argument("--out-dir", default=DEFAULT_OUT_DIR, help="parent directory for outputs (default: runs)")
    g = r.add_argument_group("strategy C (agent) options")
    g.add_argument("--agent-mode", choices=["mock", "live"], default="mock",
                   help="mock = offline simulated model (default, no key); live = real model, must be chosen explicitly")
    g.add_argument("--mock-profile", choices=["valid", "fault"], default=None,
                   help="mock only: valid (default) | fault (inject invalid outputs / timeouts)")
    g.add_argument("--fault-plan", default=None, metavar="DAY:KIND,...",
                   help=f"mock fault profile only: override the injected faults; kinds: {', '.join(FAULT_KINDS)}")
    g.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS,
                   help=f"global cap on model requests for the whole run (default {DEFAULT_MAX_REQUESTS})")
    g.add_argument("--request-timeout", type=float, default=60.0, help="live mode: per-request timeout in seconds (default 60)")
    g.add_argument("--prompt-version", choices=available_prompt_versions(), default=DEFAULT_PROMPT_VERSION,
                   help="frozen prompt version for strategy C (default c-v1)")

    e = sub.add_parser("eval", help="batch-evaluate A/B/C on a frozen suite (eval_v1 / retest_v1)")
    e.add_argument("--suite", choices=available_suites(), default="eval_v1", help="frozen suite (default eval_v1)")
    e.add_argument("--scenarios", nargs="+", default=None, help="override the suite's scenario list (trial runs)")
    e.add_argument("--seeds", nargs="+", type=int, default=None, help="override the suite's seeds (trial runs; frozen seeds of another suite are refused)")
    e.add_argument("--days", type=int, default=DEFAULT_RULES.default_horizon_days, help="episode length (default 30; e.g. 10 for a cheap trial)")
    e.add_argument("--strategies", nargs="+", default=["A", "B", "C"], help="default A B C (B and C are required)")
    e.add_argument("--out-dir", default=None, help="default: runs/eval_<suite>_<agent_mode>")
    e.add_argument("--run-tag", default=None, help="free label stored in the metadata (e.g. before / after a prompt change)")
    e.add_argument("--resume", action="store_true", help="reuse valid completed episodes in --out-dir and only run missing ones")
    eg = e.add_argument_group("strategy C (agent) options")
    eg.add_argument("--agent-mode", choices=["mock", "live"], default="mock",
                    help="mock = offline simulated model (default); live = real model, must be chosen explicitly")
    eg.add_argument("--mock-profile", choices=["valid", "fault"], default=None, help="mock only")
    eg.add_argument("--fault-plan", default=None, metavar="DAY:KIND,...", help="mock fault profile only (applies to every episode)")
    eg.add_argument("--max-requests", type=int, default=EVAL_DEFAULT_MAX_REQUESTS,
                    help=f"GLOBAL hard cap on model requests across the whole batch (default {EVAL_DEFAULT_MAX_REQUESTS})")
    eg.add_argument("--request-timeout", type=float, default=60.0, help="live mode: per-request timeout in seconds (default 60)")
    eg.add_argument("--prompt-version", choices=available_prompt_versions(), default=DEFAULT_PROMPT_VERSION,
                    help="frozen prompt version for strategy C (default c-v1)")

    x = sub.add_parser("inspect-diff", help="day-by-day attribution of one episode: target vs base")
    x.add_argument("episode_dir", help="e.g. runs/eval_eval_v1_mock/episodes/retraction_overlap_seed101_days30")
    x.add_argument("--base", default="B")
    x.add_argument("--target", default="C")
    x.add_argument("--top", type=int, default=DEFAULT_TOP, help=f"how many most-adverse days to show (default {DEFAULT_TOP})")
    x.add_argument("--json", action="store_true", help="print the structured result as JSON")

    c = sub.add_parser(
        "compare",
        aliases=["compare-evals", "compare-runs", "eval-compare"],
        help="compare two saved evaluations (before/after prompt versions) episode by episode",
    )
    c.add_argument("dirs", nargs="*", metavar="BEFORE AFTER", help="two eval output directories")
    c.add_argument("--before", "--before-dir", dest="before_opt", metavar="DIR", help="before (baseline) eval directory")
    c.add_argument("--after", "--after-dir", dest="after_opt", metavar="DIR", help="after eval directory")
    c.add_argument("--json", action="store_true", help="print the structured paired comparison as JSON")
    c.add_argument("--out", default=None, metavar="FILE", help="also write the rendered comparison to this file")

    v = sub.add_parser("replay", help="pretty-print a day range from a finished run")
    v.add_argument("run_dir", help="e.g. runs/demo_seed42_days30")
    v.add_argument("--days", nargs=2, type=int, metavar=("FIRST", "LAST"), default=[8, 10])
    v.add_argument("--strategies", nargs="+", default=None)
    return p


def _build_adapter(args: argparse.Namespace, parser: argparse.ArgumentParser, env: Mapping[str, str], transport):
    plan = None
    if args.fault_plan is not None:
        if args.agent_mode == "mock" and args.mock_profile != "fault":
            parser.error("--fault-plan needs --mock-profile fault")
        try:
            plan = parse_fault_plan(args.fault_plan)
        except ValueError as exc:
            parser.error(str(exc))
    try:
        return make_adapter(
            args.agent_mode,
            profile=args.mock_profile,
            fault_plan=plan,
            env=env,
            timeout_s=args.request_timeout,
            transport=transport,
        )
    except (ConfigError, ValueError) as exc:
        parser.error(str(exc))


def _scan_outputs(target: Path, secrets: Sequence[str]) -> list[str]:
    """Defence in depth: scrub (and report) any API key found in the written files."""
    hits = []
    for name in OUTPUT_FILES:
        path = target / name
        text = path.read_text(encoding="utf-8")
        cleaned = redact(text, secrets)
        if cleaned != text:
            path.write_text(cleaned, encoding="utf-8")
            hits.append(name)
    return hits


def _cmd_run(args: argparse.Namespace, parser: argparse.ArgumentParser, env: Mapping[str, str], transport) -> int:
    if args.days < 1:
        parser.error("--days must be >= 1")
    if args.scenario not in available_scenarios():
        parser.error(f"unknown scenario '{args.scenario}'; available: {', '.join(available_scenarios())}")
    names = list(dict.fromkeys(args.strategies))
    for n in names:
        if n not in available_strategies():
            parser.error(f"unknown strategy '{n}'; available: {', '.join(available_strategies())}")
    if args.max_requests < 1:
        parser.error("--max-requests must be >= 1")
    if args.request_timeout <= 0:
        parser.error("--request-timeout must be > 0")

    uses_agent = "C" in names
    if not uses_agent and (args.agent_mode == "live" or args.mock_profile or args.fault_plan):
        parser.error("--agent-mode / --mock-profile / --fault-plan only apply together with strategy C")
    adapter = _build_adapter(args, parser, env, transport) if uses_agent else None

    target, episodes = run_experiment(
        args.scenario, args.seed, args.days, names, args.out_dir,
        adapter=adapter, max_requests=args.max_requests, request_timeout_s=args.request_timeout,
        prompt_version=args.prompt_version,
    )
    stage = "M2" if uses_agent else "M1"
    print(f"Agent Economy Lab {stage} | scenario={args.scenario} seed={args.seed} days={args.days} strategies={' '.join(names)}")
    print(f"初始现金 {fmt_yuan(DEFAULT_RULES.initial_cash_cents)}; 合成数据, 不代表真实商店收益")
    print("每日现金流守恒/库存守恒/非负检查: 全部通过 (任一失败会直接抛出 InvariantError)")
    print()
    print(reporting.format_summary_table(episodes))
    print()
    if uses_agent:
        print(reporting.format_agent_block(episodes))
        print()

    secrets = collect_secrets(env)
    leaked = _scan_outputs(target, secrets) if secrets else []
    if uses_agent and adapter.agent_mode == "live":
        print("密钥泄漏检查: " + ("未发现密钥" if not leaked else f"发现并已清除 {leaked}"))
    print(f"输出目录: {target}")
    for name in OUTPUT_FILES:
        print(f"  - {target / name}")
    print(f"查看第 8-10 天回放: python -m economy replay {target} --days 8 10")
    if leaked:
        print("错误: 输出文件中检测到 API 密钥, 已清除; 请检查日志来源", file=sys.stderr)
        return 3
    return 0


def _cmd_replay(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    path = Path(args.run_dir) / "replay.jsonl"
    if not path.exists():
        parser.error(f"{path} not found; run `python -m economy run ...` first")
    first, last = args.days
    if first > last:
        parser.error("--days FIRST must be <= LAST")
    print(reporting.render_replay(reporting.load_replay(path), first, last, args.strategies))
    return 0


def _eval_settings(args: argparse.Namespace, parser: argparse.ArgumentParser) -> EvalSettings:
    suite = get_suite(args.suite)
    scenarios = tuple(dict.fromkeys(args.scenarios or suite.scenarios))
    seeds = tuple(dict.fromkeys(args.seeds if args.seeds is not None else suite.seeds))
    for sc in scenarios:
        if sc not in available_scenarios():
            parser.error(f"unknown scenario '{sc}'; available: {', '.join(available_scenarios())}")
    for sd in seeds:
        owner = seed_owner(sd)
        if owner is not None and owner != suite.name:
            parser.error(f"seed {sd} is reserved for '{owner}' and must not be mixed into suite '{suite.name}'")
    names = tuple(dict.fromkeys(args.strategies))
    for n in names:
        if n not in available_strategies():
            parser.error(f"unknown strategy '{n}'; available: {', '.join(available_strategies())}")
    if "B" not in names or "C" not in names:
        parser.error("eval compares C against B: --strategies must include both B and C")
    if args.days < 2:
        parser.error("--days must be >= 2")
    if args.max_requests < 1:
        parser.error("--max-requests must be >= 1")
    if args.request_timeout <= 0:
        parser.error("--request-timeout must be > 0")
    plan = None
    if args.fault_plan is not None:
        try:
            plan = parse_fault_plan(args.fault_plan)
        except ValueError as exc:
            parser.error(str(exc))
    return EvalSettings(
        suite=suite.name, scenarios=scenarios, seeds=seeds, days=args.days, strategies=names,
        agent_mode=args.agent_mode, mock_profile=args.mock_profile, fault_plan=plan,
        max_requests=args.max_requests, request_timeout_s=args.request_timeout,
        prompt_version=args.prompt_version, run_tag=args.run_tag,
    )


def _cmd_eval(args: argparse.Namespace, parser: argparse.ArgumentParser, env: Mapping[str, str], transport) -> int:
    settings = _eval_settings(args, parser)
    adapter = _build_adapter(args, parser, env, transport)  # live without a key exits here, before anything runs
    out_dir = Path(args.out_dir) if args.out_dir else default_eval_out_dir(settings.suite, settings.agent_mode)
    outcome = run_eval(
        settings,
        adapter,
        out_dir,
        resume=args.resume,
        progress=lambda msg: print(msg, file=sys.stderr, flush=True),
    )
    s = outcome.summary

    secrets = collect_secrets(env)
    leaked = scan_tree(out_dir, secrets) if secrets else []
    print(f"Agent Economy Lab M3 eval | suite={s['suite']}{'' if s['frozen_suite_complete'] else ' (自定义子集, 非完整冻结评测集)'} "
          f"episodes={s['episodes']} days={s['days']} strategies={' '.join(s['strategies'])}")
    print(f"agent_mode={s['agent_mode']} | is_real_model={str(s['is_real_model']).lower()} | model_id={s['model_id']} | "
          f"prompt_version={s['prompt_version']} | run_tag={s['run_tag']}")
    print(("⚠ " if not s["is_real_model"] else "ℹ ") + s["disclaimer"])
    print()
    pad, widths = reporting._pad, (20, 6, 14, 14, 14, 12, 8, 6)
    print("".join(pad(h, w) for h, w in zip(("情景", "种子", "A净收益", "B净收益", "C净收益", "C-B", "回退天", "请求"), widths)))
    for r in outcome.rows:
        a = "—" if r["a_net_profit_cents"] is None else fmt_yuan(r["a_net_profit_cents"])
        cells = (r["scenario"], str(r["seed"]), a, fmt_yuan(r["b_net_profit_cents"]), fmt_yuan(r["c_net_profit_cents"]),
                 ("+" if r["c_minus_b_cents"] > 0 else "") + fmt_yuan(r["c_minus_b_cents"]), str(r["c_fallback_days"]), str(r["c_requests"]))
        print("".join(pad(c, w) for c, w in zip(cells, widths)))
    print()
    print(f"C−B 全部 {s['episodes']} 局(分): {s['c_minus_b_all_cents']}")
    print(f"C−B 均值 {s['c_minus_b_mean_cents']} 分 | 胜/平/负 {s['wins']}/{s['ties']}/{s['losses']}")
    w = s["worst_episode"]
    print(f"最差一局: {w['scenario']} seed={w['seed']} C−B={w['c_minus_b_cents']} 分")
    print(f"  回放: {w['replay_command']}")
    print(f"  归因: {w['inspect_command']}")
    api = s["model_api"]
    cost = "null" if api["total_api_cost_usd"] is None else f"{api['total_api_cost_usd']:g}"
    print(f"模型/API(与虚拟现金分列): total_requests={api['total_requests']}/{api['max_requests']} | "
          f"total_tokens={api['total_tokens']}{'(估算)' if api['tokens_estimated'] else ''} | total_api_cost_usd={cost}")
    lat = api.get("latency") or {}
    if lat.get("count"):
        print(f"延迟(ms, 已计时 {lat['count']}/{api['total_requests']} 次请求): mean={lat['mean_ms']} | "
              f"p50={lat['p50_ms']} | p95={lat['p95_ms']} | max={lat['max_ms']} | total={lat['total_ms']}")
    else:
        print("延迟(ms): 无已计时记录（超时 / API 错误没有 latency_ms）")
    print(f"回退: {s['fallback_days']}/{s['decision_days']} 个决策日, overall_fallback_rate="
          f"{'N/A' if s['overall_fallback_rate'] is None else format(s['overall_fallback_rate'] * 100, '.2f') + '%'}, "
          f"reasons={s['fallback_reasons']}")
    if secrets:
        print("密钥泄漏扫描(全部产物): " + ("未发现密钥" if not leaked else f"发现并已清除 {leaked}"))
    print(f"输出目录: {out_dir}")
    for name in ("eval_results.csv", "eval_summary.json", "eval_report.md"):
        print(f"  - {out_dir / name}")
    print(f"  - {out_dir / 'episodes'}/<scenario>_seed<seed>_days{s['days']}/{{daily.csv,replay.jsonl,summary.json}}")
    if leaked:
        print("错误: 输出文件中检测到 API 密钥, 已清除; 请检查日志来源", file=sys.stderr)
        return 3
    return 0


def _cmd_inspect(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    try:
        res = compute_diff(args.episode_dir, args.base, args.target, args.top)
    except DiffError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(render_diff(res), end="")
    return 0


def _cmd_compare(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if len(args.dirs) == 2 and not (args.before_opt or args.after_opt):
        before, after = args.dirs
    elif not args.dirs and args.before_opt and args.after_opt:
        before, after = args.before_opt, args.after_opt
    else:
        parser.error("provide two eval directories: `compare BEFORE AFTER` or `--before DIR --after DIR`")
    try:
        result = compare_evaluations(before, after)
    except CompareError as exc:
        parser.error(str(exc))
    rendered = render_compare(result)
    if args.out:
        Path(args.out).write_text(rendered, encoding="utf-8")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(rendered, end="")
    return 0


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None, *, transport=None) -> int:
    """``env`` / ``transport`` are injectable for tests (default: os.environ / urllib)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "run":
        return _cmd_run(args, parser, dict(os.environ) if env is None else env, transport)
    if args.command == "eval":
        return _cmd_eval(args, parser, dict(os.environ) if env is None else env, transport)
    if args.command == "inspect-diff":
        return _cmd_inspect(args, parser)
    if args.command in ("compare", "compare-evals", "compare-runs", "eval-compare"):
        return _cmd_compare(args, parser)
    return _cmd_replay(args, parser)


if __name__ == "__main__":
    sys.exit(main())
