#!/usr/bin/env bash
# Ventoy-UI 起動スクリプト (antiX/runit の run スクリプトからも使われるフォールバック)
set -euo pipefail
cd "$(cd "$(dirname "$0")" && pwd)"
exec python3 "$(dirname "$0")/app.py"
