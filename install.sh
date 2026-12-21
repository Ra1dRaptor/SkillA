#!/usr/bin/env bash
# 严谨研发协议 · 一键安装（macOS / Linux）
# 用法：在解压后的目录执行  bash install.sh [--clean]
#
# 设计：本脚本只做「探测 + 调用」。复制、备份、回滚、版本校验全部由
# scripts/install.py 的五阶段事务完成——启动器与升级器共用同一份规则，
# 避免两处实现漂移（审核 F11）。

set -eu

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.workbuddy/skills/engineering-research-protocol"

echo "来源：$SRC"
echo "目标：$DEST"

PY="$(command -v python3 || command -v python || true)"
if [ -z "$PY" ]; then
  echo "[FAIL] 未找到 python3。macOS 可执行：xcode-select --install"
  exit 1
fi

# 将当前调用的参数逐个原样传递给同一个安装器。
exec "$PY" "$SRC/scripts/install.py" "$@"
