#!/usr/bin/env bash
# 转售分支追查 + 凭证更正 端到端试跑入口。
#
# 前置（二选一）：
#   本地直跑：
#     python3 scripts/load_samples.py --reset
#     DB_PATH="$PWD/data/inventory.db" python3 run.py &
#     bash scripts/demo_walkthrough.sh
#   Docker Compose：
#     docker compose up --build -d        # 容器首启会自动播种样例
#     bash scripts/demo_walkthrough.sh     # 默认访问 http://127.0.0.1:8000
#
# 可用 BASE_URL 覆盖地址，例如：BASE_URL=http://localhost:8000 bash scripts/demo_walkthrough.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

echo "==> 等待服务健康检查：$BASE_URL/healthz"
for i in $(seq 1 60); do
  if curl -fsS "$BASE_URL/healthz" >/dev/null 2>&1; then
    echo "==> 服务已就绪"
    break
  fi
  if [ "$i" -eq 60 ]; then
    echo "服务在 60 秒内未就绪，请先启动服务（python run.py 或 docker compose up）" >&2
    exit 1
  fi
  sleep 1
done

echo "==> 执行转售分支追查 + 凭证更正全流程断言（samples/）"
python3 "$SCRIPT_DIR/demo_flow.py" --base "$BASE_URL" --samples "$ROOT_DIR/samples"
