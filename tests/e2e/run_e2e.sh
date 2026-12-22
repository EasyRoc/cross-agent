#!/usr/bin/env bash
# cross-agent 端到端回归一键运行器
#
# 用法:  tests/e2e/run_e2e.sh
# 前提:  仓库根目录存在 .venv；端口 9377/8123（可用 E2E_MOCK_PORT/E2E_APP_PORT 覆盖）空闲
# 流程:  临时隔离目录启动 mock LLM + 应用 → 基础回归（41 项断言）
#        → 杀进程重启 → 重启恢复场景 → 全部退出清理
#
# mock LLM 是有状态的（前 6 请求 429、首轮质量审核固定不通过），
# 由本脚本每次全新启动，验证退避重试与质量审核回退重采集链路。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PY="$REPO_ROOT/.venv/bin/python"
UVICORN="$REPO_ROOT/.venv/bin/uvicorn"
WORK_DIR="$(mktemp -d /tmp/crossagent_e2e_run.XXXXXX)"
MOCK_PORT="${E2E_MOCK_PORT:-9377}"
APP_PORT="${E2E_APP_PORT:-8123}"
BASE_URL="http://127.0.0.1:$APP_PORT"
export E2E_REPORT_DIR="$WORK_DIR/reports"   # 供 e2e_client 校验报告图表文件落盘
export E2E_CHECKPOINT_DB="$WORK_DIR/checkpoints.db"   # 供 e2e_client 断言终态 checkpoint 清理
FAILURES=0

cleanup() {
  [[ -n "${APP_PID:-}" ]] && kill "$APP_PID" 2>/dev/null || true
  [[ -n "${MOCK_PID:-}" ]] && kill "$MOCK_PID" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup EXIT

wait_http() { # url timeout_seconds
  local i
  for ((i = 0; i < $2 * 2; i++)); do
    curl -s -o /dev/null -m 1 "$1" 2>/dev/null && return 0
    sleep 0.5
  done
  return 1
}

start_app() {
  (
    cd "$REPO_ROOT"
    DASHSCOPE_API_KEY=test-key \
    DASHSCOPE_BASE_URL="http://127.0.0.1:$MOCK_PORT/v1" \
    MILVUS_HOST=127.0.0.1 MILVUS_PORT=19555 \
    AUTH_DB_PATH="$WORK_DIR/auth.db" \
    TASK_DB_PATH="$WORK_DIR/tasks.db" \
    CHECKPOINT_DB_PATH="$WORK_DIR/checkpoints.db" \
    MEMORY_DB_PATH="$WORK_DIR/memory.db" \
    REPORT_OUTPUT_DIR="$WORK_DIR/reports" \
    JWT_SECRET_KEY=e2e-secret \
    CHAT_ANON_RATE_LIMIT=5 \
      exec "$UVICORN" app.main:app --host 127.0.0.1 --port "$APP_PORT"
  ) >>"$WORK_DIR/uvicorn.log" 2>&1 &
  APP_PID=$!
  wait_http "$BASE_URL/health" 30 || { echo "应用启动失败（见 $WORK_DIR/uvicorn.log）"; exit 1; }
}

stop_app() {
  kill "$APP_PID" 2>/dev/null || true
  wait "$APP_PID" 2>/dev/null || true
  unset APP_PID
}

echo "=== [1/5] 启动 mock LLM（端口 ${MOCK_PORT}）与隔离环境 $WORK_DIR ==="
# 端口预检：残留进程会让新 mock 起不来、回归跑到陈旧状态上
for port in "$MOCK_PORT" "$APP_PORT"; do
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "端口 $port 已被占用，请先释放（lsof -nP -iTCP:$port -sTCP:LISTEN）或用 E2E_MOCK_PORT/E2E_APP_PORT 换端口"
    exit 1
  fi
done
"$PY" "$SCRIPT_DIR/mock_llm.py" >"$WORK_DIR/mock.log" 2>&1 &
MOCK_PID=$!
wait_http "http://127.0.0.1:$MOCK_PORT/" 15 || { echo "mock 启动失败"; exit 1; }

echo "=== [2/5] 启动应用（端口 ${APP_PORT}）并运行基础回归 ==="
start_app
if E2E_BASE_URL="$BASE_URL" "$PY" "$SCRIPT_DIR/e2e_client.py"; then
  echo "--- 基础回归通过 ---"
else
  echo "--- 基础回归存在失败 ---"
  FAILURES=1
fi

echo "=== [3/5] 重启恢复场景：停在决策点 → 杀进程 → 重启 → 续决策 ==="
# 基础回归末尾会打满注册限流配额（第 22 节），先重启应用让进程内限流
# 状态清零，Phase A 的注册/登录才不受影响；随后 Phase B 再经历一次重启
stop_app
start_app
# 上下文文件指向本次隔离工作目录，多实例并行互不干扰
if E2E_BASE_URL="$BASE_URL" E2E_CTX_FILE="$WORK_DIR/restart_ctx.json" "$PY" "$SCRIPT_DIR/restart_phase_a.py"; then
  stop_app
  start_app
  if E2E_BASE_URL="$BASE_URL" E2E_CTX_FILE="$WORK_DIR/restart_ctx.json" "$PY" "$SCRIPT_DIR/restart_phase_b.py"; then
    echo "--- 重启恢复通过 ---"
  else
    echo "--- 重启恢复 Phase B 失败 ---"
    FAILURES=1
  fi
else
  echo "--- 重启恢复 Phase A 失败 ---"
  FAILURES=1
fi

echo "=== [4/5] 未配置 JWT 密钥场景：按次启动随机密钥（重启后旧登录态失效） ==="
# Phase C 自管两次应用启动（剔除 JWT_SECRET_KEY、复用工作目录的 auth.db），
# 验证安全默认：漏配密钥时重启后旧 token 401、重新登录即可
if E2E_BASE_URL="$BASE_URL" E2E_REPO_ROOT="$REPO_ROOT" E2E_WORK_DIR="$WORK_DIR" \
   E2E_MOCK_PORT="$MOCK_PORT" "$PY" "$SCRIPT_DIR/restart_phase_c.py"; then
  echo "--- JWT 随机回退通过 ---"
else
  echo "--- JWT 随机回退失败 ---"
  FAILURES=1
fi

echo "=== [5/5] 完成（工作目录 $WORK_DIR 保留供排查） ==="
exit "$FAILURES"
