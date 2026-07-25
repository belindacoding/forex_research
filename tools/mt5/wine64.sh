#!/usr/bin/env bash
# Headless MT5/Wine 调用封装（M2.5 环境裁决用）。
# 固定使用 MetaQuotes 官方 Mac 包自带的 wine64 与其 Wine prefix——
# 环境唯一化是确定性测试（同一 EA 连跑 5 次逐字节一致）的前提。
# 用法: bash tools/mt5/wine64.sh <exe> [args...]
#   例: bash tools/mt5/wine64.sh MetaEditor64.exe /compile:"C:\...\x.mq5" /log
set -euo pipefail

WINE="/Applications/MetaTrader 5.app/Contents/SharedSupport/wine/bin/wine64"
export WINEPREFIX="$HOME/Library/Application Support/net.metaquotes.wine.metatrader5"
export WINEDEBUG="${WINEDEBUG:--all}"

MT5_DIR="$WINEPREFIX/drive_c/Program Files/MetaTrader 5"
cd "$MT5_DIR"
exec "$WINE" "$@"
