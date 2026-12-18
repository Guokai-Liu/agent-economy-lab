#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

ENV_FILE="$SCRIPT_DIR/.env"
PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
DEFAULT_MODEL="deepseek-v4.1-flash-1214"

if [ ! -x "$PYTHON_BIN" ]; then
  echo "错误：未找到 $PYTHON_BIN，请确认虚拟环境已就绪。" >&2
  exit 1
fi

setup_env() {
  echo "=== 配置百炼 OpenAI 兼容接口（仅保存到本地 .env，已加入 .gitignore）==="
  printf "1) 粘贴兼容地址 (LLM_BASE_URL): "
  IFS= read -r base_url
  base_url="$(printf '%s' "$base_url" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if [ -z "$base_url" ]; then
    echo "错误：兼容地址不能为空。" >&2
    exit 1
  fi

  printf "2) 粘贴 API Key (输入不回显，粘贴后回车): "
  IFS= read -rs api_key
  echo ""
  api_key="$(printf '%s' "$api_key" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if [ -z "$api_key" ]; then
    echo "错误：API Key 不能为空。" >&2
    exit 1
  fi

  printf "3) 模型 ID [直接回车默认 %s]: " "$DEFAULT_MODEL"
  IFS= read -r model_id
  model_id="$(printf '%s' "$model_id" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if [ -z "$model_id" ]; then
    model_id="$DEFAULT_MODEL"
  fi

  umask 077
  {
    printf 'LLM_BASE_URL=%s\n' "$base_url"
    printf 'LLM_API_KEY=%s\n' "$api_key"
    printf 'LLM_MODEL=%s\n' "$model_id"
  } > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "✓ 已写入本地 .env（权限 600，模型：${model_id}）"
  echo ""
}

load_env() {
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in
      ''|\#*) continue ;;
    esac
    key="${line%%=*}"
    val="${line#*=}"
    export "$key=$val"
  done < "$ENV_FILE"
}

if [ "${1:-}" = "--setup" ]; then
  setup_env
  shift || true
elif [ ! -f "$ENV_FILE" ]; then
  setup_env
fi

load_env

if [ -z "${LLM_API_KEY:-}" ] || [ -z "${LLM_BASE_URL:-}" ] || [ -z "${LLM_MODEL:-}" ]; then
  echo "检测到 .env 配置不完整，重新引导配置..."
  setup_env
  load_env
fi

MODE="${1:-}"
if [ -z "$MODE" ]; then
  echo "当前已配置模型：${LLM_MODEL}"
  echo "请选择要运行的真实实验："
  echo "  1) smoke     — 5天冒烟测试（c-v1, demo seed=42, B vs C, 最多15次请求）"
  echo "  2) smoke-v2  — 5天冒烟测试（c-v2, demo seed=42, B vs C, 最多15次请求）"
  echo "  3) eval3     — 3局试跑（eval_v1 × seed=101, c-v1, 最多280次请求）"
  echo "  4) eval9     — 完整9局主评测（eval_v1 × seeds 101/102/103, c-v1, 最多850次请求）"
  echo "  5) retest3   — 独立复测3局配对（retest_v1 × seed=201，依次跑 c-v1 与 c-v2 并自动对比）"
  echo "  6) retest-v2 — 完整9局独立复测（retest_v1 × seeds 201/202/203, c-v2, 最多850次请求）"
  echo "  7) retest-v1 — 完整9局独立复测基线（retest_v1 × seeds 201/202/203, c-v1, 最多850次请求）"
  printf "输入编号 [直接回车默认 5]: "
  IFS= read -r choice
  choice="$(printf '%s' "$choice" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  case "${choice:-5}" in
    1|smoke) MODE="smoke" ;;
    2|smoke-v2) MODE="smoke-v2" ;;
    3|eval3) MODE="eval3" ;;
    4|eval9) MODE="eval9" ;;
    5|retest3) MODE="retest3" ;;
    6|retest-v2) MODE="retest-v2" ;;
    7|retest-v1) MODE="retest-v1" ;;
    *) echo "无效选项：$choice" >&2; exit 1 ;;
  esac
fi

RUN_PREFIX=()
if command -v caffeinate >/dev/null 2>&1; then
  RUN_PREFIX=(caffeinate -i)
fi

case "$MODE" in
  smoke)
    echo ">>> 开始 5 天百炼 Live 冒烟测试（模型：${LLM_MODEL}）..."
    "${RUN_PREFIX[@]}" "$PYTHON_BIN" -m economy run \
      --seed 42 --days 5 --strategies B C \
      --agent-mode live --max-requests 15 --request-timeout 60 \
      --out-dir runs/live_smoke
    echo ""
    echo ">>> 策略 C 第 1–4 天工具调用回放："
    "$PYTHON_BIN" -m economy replay runs/live_smoke/demo_seed42_days5 --days 1 4 --strategies C
    ;;
  smoke-v2)
    echo ">>> 开始 5 天百炼 Live 冒烟测试（c-v2，模型：${LLM_MODEL}）..."
    "${RUN_PREFIX[@]}" "$PYTHON_BIN" -m economy run \
      --seed 42 --days 5 --strategies B C --prompt-version c-v2 \
      --agent-mode live --max-requests 15 --request-timeout 60 \
      --out-dir runs/live_smoke_v2
    echo ""
    echo ">>> 策略 C(c-v2) 第 1–4 天工具调用回放："
    "$PYTHON_BIN" -m economy replay runs/live_smoke_v2/demo_seed42_days5 --days 1 4 --strategies C
    ;;
  eval3)
    echo ">>> 开始 3 局低成本试跑（eval_v1, seed=101, 模型：${LLM_MODEL}，防休眠+支持断点续跑）..."
    "${RUN_PREFIX[@]}" "$PYTHON_BIN" -m economy eval \
      --suite eval_v1 --seeds 101 --days 30 --strategies A B C \
      --agent-mode live --max-requests 280 --request-timeout 60 --resume \
      --out-dir runs/eval_v1_live_3ep --run-tag live-c-v1-3ep
    ;;
  eval9)
    echo ">>> 开始完整 9 局主评测（eval_v1, seeds 101/102/103, 模型：${LLM_MODEL}，防休眠+自动复用已完成局）..."
    "${RUN_PREFIX[@]}" "$PYTHON_BIN" -m economy eval \
      --suite eval_v1 --days 30 --strategies A B C \
      --agent-mode live --max-requests 850 --request-timeout 60 --resume \
      --out-dir runs/eval_v1_live_c_v1 --run-tag live-c-v1
    ;;
  retest3)
    echo ">>> 开始独立复测 3 局配对（retest_v1, seed=201，先 c-v1 后 c-v2，防休眠+支持断点续跑）..."
    "${RUN_PREFIX[@]}" "$PYTHON_BIN" -m economy eval \
      --suite retest_v1 --seeds 201 --days 30 --strategies A B C --prompt-version c-v1 \
      --agent-mode live --max-requests 280 --request-timeout 60 --resume \
      --out-dir runs/retest_v1_live_3ep_v1 --run-tag retest-3ep-c-v1
    "${RUN_PREFIX[@]}" "$PYTHON_BIN" -m economy eval \
      --suite retest_v1 --seeds 201 --days 30 --strategies A B C --prompt-version c-v2 \
      --agent-mode live --max-requests 280 --request-timeout 60 --resume \
      --out-dir runs/retest_v1_live_3ep_v2 --run-tag retest-3ep-c-v2
    echo ""
    echo ">>> 自动输出 c-v1 vs c-v2 配对对比："
    "$PYTHON_BIN" -m economy compare runs/retest_v1_live_3ep_v1 runs/retest_v1_live_3ep_v2
    ;;
  retest-v1)
    echo ">>> 开始完整 9 局独立复测基线（retest_v1, c-v1, 模型：${LLM_MODEL}，防休眠+自动复用已完成局）..."
    "${RUN_PREFIX[@]}" "$PYTHON_BIN" -m economy eval \
      --suite retest_v1 --days 30 --strategies A B C --prompt-version c-v1 \
      --agent-mode live --max-requests 850 --request-timeout 60 --resume \
      --out-dir runs/retest_v1_live_c_v1 --run-tag retest-c-v1
    ;;
  retest-v2)
    echo ">>> 开始完整 9 局独立复测改进版（retest_v1, c-v2, 模型：${LLM_MODEL}，防休眠+自动复用已完成局）..."
    "${RUN_PREFIX[@]}" "$PYTHON_BIN" -m economy eval \
      --suite retest_v1 --days 30 --strategies A B C --prompt-version c-v2 \
      --agent-mode live --max-requests 850 --request-timeout 60 --resume \
      --out-dir runs/retest_v1_live_c_v2 --run-tag retest-c-v2
    ;;
  *)
    echo "用法: ./run_live.sh [--setup] [smoke|smoke-v2|eval3|eval9|retest3|retest-v1|retest-v2]" >&2
    exit 1
    ;;
esac
