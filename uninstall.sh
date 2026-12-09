#!/bin/bash
# ============================================================
# antiX-UI Uninstall Script for antiX Linux (runit)
# Usage: sudo bash uninstall.sh
# ============================================================
set -euo pipefail

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
APP_PORT=3355

PRIMARY_USER=$(getent passwd 1000 | cut -d: -f1 2>/dev/null || echo "")
if [[ -z "$PRIMARY_USER" && -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
  PRIMARY_USER="$SUDO_USER"
fi
if [[ -n "$PRIMARY_USER" ]]; then
  TARGET_HOME=$(getent passwd "$PRIMARY_USER" | cut -d: -f6)
else
  TARGET_HOME="$HOME"
fi
APP_DIR="$TARGET_HOME/workspace/antixui/antixui-main"

log()  { echo -e "${GREEN}[✔]${NC} $1"; }
warn() { echo -e "${YELLOW}[!]${NC} $1"; }
err()  { echo -e "${RED}[✘]${NC} $1"; exit 1; }
info() { echo -e "${CYAN}[i]${NC} $1"; }

[[ $EUID -eq 0 ]] || err "root で実行してください (sudo bash uninstall.sh)"

# --- runit サービス停止・削除 ---
if [[ -e /etc/service/antixui ]]; then
  log "antiX-UI サービスを停止..."
  SVDIR=/etc/service sv down antixui >/dev/null 2>&1 || true
  sleep 1
  rm -f /etc/service/antixui
  log "runit リンクを削除しました (/etc/service/antixui)"
fi
if [[ -d /etc/sv/antixui ]]; then
  rm -rf /etc/sv/antixui
  log "runit サービス定義を削除しました (/etc/sv/antixui)"
fi
# 旧 sysvinit サービスが残っていれば削除
if [[ -f /etc/init.d/antixui ]]; then
  /etc/init.d/antixui stop >/dev/null 2>&1 || true
  rm -f /etc/init.d/antixui
  log "旧 sysvinit サービスを削除しました (/etc/init.d/antixui)"
fi

# --- Tailscale serve 解除 ---
if command -v tailscale >/dev/null 2>&1 && tailscale status >/dev/null 2>&1; then
  tailscale serve --https=$APP_PORT off >/dev/null 2>&1 || true
  log "Tailscale serve (HTTPS:$APP_PORT) を解除しました"
fi

# --- sudoers 削除 ---
if [[ -n "$PRIMARY_USER" && -f "/etc/sudoers.d/${PRIMARY_USER}-nopasswd" ]]; then
  rm -f "/etc/sudoers.d/${PRIMARY_USER}-nopasswd"
  log "sudoers を削除しました (/etc/sudoers.d/${PRIMARY_USER}-nopasswd)"
fi
rm -f /etc/sudoers.d/antixui-systemctl 2>/dev/null || true

# --- 旧 systemctl shim があれば削除 ---
if [[ -f /usr/local/bin/systemctl ]] && grep -q "systemctl shim for antiX" /usr/local/bin/systemctl 2>/dev/null; then
  rm -f /usr/local/bin/systemctl
  log "旧 systemctl shim を削除しました"
fi

# --- アプリケーション削除 ---
if [[ -d "$APP_DIR" ]]; then
  rm -rf "$APP_DIR"
  log "アプリケーションを削除しました ($APP_DIR)"
fi
# workspace/antixui 配下が空なら親ディレクトリも削除する
rmdir "$TARGET_HOME/workspace/antixui" >/dev/null 2>&1 || true

echo ""
echo -e "${GREEN}============================================${NC}"
echo -e "${GREEN}  ✅ antiX-UI アンインストール完了${NC}"
echo -e "${GREEN}============================================${NC}"
echo ""
info "同梱アプリ (selfcode / Easy LXD / VM Manager 等) のインストール先"
info " (~/workspace/selfcode, ~/workspace/easylxd など) と"
info " /var/log/antixui.log は削除していません。必要に応じて手動で削除してください。"
echo ""
