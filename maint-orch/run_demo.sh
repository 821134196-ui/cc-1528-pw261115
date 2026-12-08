#!/usr/bin/env bash
# 一键运行维护编排工具的完整对照演示（自动起停健康模拟器子进程）。
set -euo pipefail
cd "$(dirname "$0")"
exec python3 -m maint.cli demo "$@"
