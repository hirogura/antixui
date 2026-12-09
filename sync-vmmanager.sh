#!/usr/bin/env bash
# antiX-UI に同梱された VM Manager ソースをインストール先へ反映する。
# venv / 生成された設定・ログは保持する。noVNC もシステム配置先へ反映する。
set -euo pipefail

# sudo 経由でも対象ユーザーのホームを使う
PRIMARY_USER=$(getent passwd 1000 | cut -d: -f1 2>/dev/null || echo "")
if [[ -z "$PRIMARY_USER" && -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
  PRIMARY_USER="$SUDO_USER"
fi
if [[ -n "$PRIMARY_USER" ]]; then
  TARGET_HOME=$(getent passwd "$PRIMARY_USER" | cut -d: -f6)
else
  TARGET_HOME="${SUDO_USER:+$(getent passwd "$SUDO_USER" | cut -d: -f6)}"
  TARGET_HOME="${TARGET_HOME:-$HOME}"
fi

SRC="$TARGET_HOME/workspace/antixui/antixui-main/vmmanager"
NEW_DEST="$TARGET_HOME/workspace/vmmanager/vmmanager-main"
LEGACY_DEST="/opt/vm-manage"
NOVNC_DIR="/usr/share/novnc"

[[ -d "$SRC" ]] || { echo "同梱ソースが見つかりません: $SRC" >&2; exit 1; }
if [[ -d "$NEW_DEST" ]]; then
  DEST="$NEW_DEST"
elif [[ -d "$LEGACY_DEST" ]]; then
  DEST="$LEGACY_DEST"
else
  echo "VM Manager のインストール先が見つかりません。先にインストールしてください。" >&2
  exit 1
fi

echo "同梱ソースを反映します: $SRC -> $DEST"
tar -C "$SRC" \
  --exclude='venv' --exclude='websockify-targets.cfg' --exclude='logs' \
  -cf - . | tar -C "$DEST" -xf -

if [[ -d "$SRC/novnc/core" && -d "$NOVNC_DIR" ]]; then
  echo "noVNC を反映します: $NOVNC_DIR"
  cp -a "$SRC/novnc/." "$NOVNC_DIR/"
fi

# runit サービス定義を (再)生成する (VM Manager は root 起動)
mkdir -p /etc/sv/vm-manage
cat > /etc/sv/vm-manage/run <<EOF
#!/bin/sh
exec 2>&1
cd "${DEST}"
exec "${DEST}/venv/bin/python" "${DEST}/app.py" >>/var/log/vm-manage.log 2>&1
EOF
chmod 755 /etc/sv/vm-manage/run
ln -sfn /etc/sv/vm-manage /etc/service/vm-manage

SVDIR=/etc/service sv restart vm-manage 2>/dev/null || true
echo "VM Manager を反映し、サービスを再起動しました。"
