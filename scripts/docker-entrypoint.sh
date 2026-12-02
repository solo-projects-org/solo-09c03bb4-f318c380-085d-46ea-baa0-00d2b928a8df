#!/bin/sh
# 容器入口：首次启动且数据库为空时自动载入样例（V1 组织树 + 2026-11 凭证），
# 然后交给 gunicorn。重复启动不会重复播种。
set -e

echo "[entrypoint] 检查并载入样例数据（如库为空）..."
python scripts/load_samples.py --if-empty

echo "[entrypoint] 启动 Web 服务: $*"
exec "$@"
