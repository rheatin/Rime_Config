#!/usr/bin/env bash
# ==============================================================================
# Rime 统一跨平台薄入口 (macOS / Linux)
# 用法:
#   ./rime.sh init [--auto] [--reset-key] [--skip-wizard]
#   ./rime.sh apply [--force] [--quiet]
#   ./rime.sh sync [--auto] [--quiet]
#   ./rime.sh status
#   ./rime.sh update-lock [--commit]
# 远程一键引导:
#   curl -fsSL https://raw.githubusercontent.com/rheatin/Rime_Config/main/rime.sh | bash
# ==============================================================================

set -euo pipefail

REPO_URL="${RIME_REPO_URL:-https://github.com/rheatin/Rime_Config.git}"
REPO_DIR=""

if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  CANDIDATE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ -f "$CANDIDATE_DIR/tools/rime_ctl.py" ]; then
    REPO_DIR="$CANDIDATE_DIR"
  fi
fi

if [ -z "$REPO_DIR" ]; then
  REPO_DIR="${RIME_CONFIG_DIR:-$HOME/Rime_Config}"
  if ! command -v git >/dev/null 2>&1; then
    echo "❌ 未找到 git，请先安装 Git（macOS 可运行 xcode-select --install）。" >&2
    exit 1
  fi
  if [ ! -d "$REPO_DIR/.git" ]; then
    echo "📥 正在克隆配置仓库至 $REPO_DIR ..."
    git clone "$REPO_URL" "$REPO_DIR"
  elif [ ! -f "$REPO_DIR/tools/rime_ctl.py" ]; then
    echo "📡 正在更新配置仓库 $REPO_DIR ..."
    git -C "$REPO_DIR" pull --rebase --autostash origin main || true
  fi
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "❌ 未找到 python3，请先安装 Python 3（macOS 可运行 xcode-select --install 或 brew install python）。" >&2
  exit 1
fi

if [ $# -eq 0 ]; then
  exec python3 "$REPO_DIR/tools/rime_ctl.py" init
else
  exec python3 "$REPO_DIR/tools/rime_ctl.py" "$@"
fi
