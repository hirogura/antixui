#!/usr/bin/env bash
# antiX-UI に同梱された Ventoy-UI ソースをインストール先へ反映する。
set -euo pipefail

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

SRC="$TARGET_HOME/workspace/antixui/antixui-main/ventoyui"
NEW_DEST="$TARGET_HOME/workspace/ventoyui/ventoyui-main"
LEGACY_DEST="/opt/ventoy-ui"

[[ -f "$SRC/app.py" ]] || { echo "同梱ソースが見つかりません: $SRC" >&2; exit 1; }
if [[ -d "$NEW_DEST" ]]; then
  DEST="$NEW_DEST"
elif [[ -d "$LEGACY_DEST" ]]; then
  DEST="$LEGACY_DEST"
else
  echo "Ventoy-UI のインストール先が見つかりません。先にインストールしてください。" >&2
  exit 1
fi

echo "同梱ソースを反映します: $SRC -> $DEST"
cp -a "$SRC/." "$DEST/"

# runit サービス定義を (再)生成する (USB 書き込みのため root 起動)
mkdir -p /etc/sv/ventoy-ui
cat > /etc/sv/ventoy-ui/run <<EOF
#!/bin/sh
exec 2>&1
cd "${DEST}"
exec /usr/bin/python3 "${DEST}/app.py" >>/var/log/ventoy-ui.log 2>&1
EOF
chmod 755 /etc/sv/ventoy-ui/run
ln -sfn /etc/sv/ventoy-ui /etc/service/ventoy-ui
SVDIR=/etc/service sv restart ventoy-ui 2>/dev/null || true
echo "Ventoy-UI を反映し、サービスを再起動しました。"
