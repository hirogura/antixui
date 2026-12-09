#!/bin/bash
# ============================================================
# antiX-UI Setup Script for antiX Linux (runit / Debian trixie)
# ------------------------------------------------------------
# Usage: sudo bash setup.sh [--branch <name>] [--no-restart]
#
# This script:
# 1. Installs system dependencies (apt)
# 2. Sets up passwordless sudoers for the primary user
# 3. Deploys antiX-UI to ~/workspace/antixui/antixui-main
#    (from the directory containing this script; no GitHub clone needed)
# 4. Creates a Python venv and installs requirements
# 5. Registers the runit service (/etc/sv/antixui + /etc/service/antixui)
#    running as the primary user via setpriv
# 6. Ensures tailscaled runit service and Tailscale serve (HTTPS:3355)
# 7. Syncs bundled app sources to already-installed copies
# ============================================================
set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

APP_NAME="antiX-UI"
APP_PORT=3355
BRANCH="main"
NO_RESTART=0

# インストール先はプライマリユーザーのホーム配下に統一する。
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
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
WORKSPACE_DIR="$TARGET_HOME/workspace/antixui"
APP_DIR="$WORKSPACE_DIR/antixui-main"     # git ワークスペース (コードのみ)

log()  { echo -e "${GREEN}[✔]${NC} $1"; }
warn() { echo -e "${YELLOW}[!]${NC} $1"; }
err()  { echo -e "${RED}[✘]${NC} $1"; exit 1; }
info() { echo -e "${CYAN}[i]${NC} $1"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --branch)
      [[ $# -ge 2 ]] || err "--branch requires a value"
      BRANCH="$2"
      shift 2
      ;;
    --no-restart)
      NO_RESTART=1
      shift
      ;;
    *)
      err "Unknown option: $1"
      ;;
  esac
done

[[ $EUID -eq 0 ]] || err "root で実行してください (sudo bash setup.sh)"
[[ -f "$SRC_DIR/main.py" ]] || err "setup.sh と同じディレクトリに main.py が見つかりません: $SRC_DIR"

# --- 依存パッケージ ---
# python3-dbus / python3-gi は ConnMan Wi-Fi エージェント (D-Bus) 用。
# connman は antiX 標準のネットワークマネージャ (NetworkManager の代替)。
log "依存パッケージをインストール中..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq || true
apt-get install -y -qq python3 python3-pip python3-venv git curl ca-certificates \
  connman python3-dbus python3-gi >/dev/null

# --- 旧 antixui (systemctl shim + sysvinit) の残骸を片付ける ---
if [[ -f /usr/local/bin/systemctl ]] && grep -q "systemctl shim for antiX" /usr/local/bin/systemctl 2>/dev/null; then
  log "旧 systemctl shim (/usr/local/bin/systemctl) を削除します (antiX-UI は shim 不要です)"
  rm -f /usr/local/bin/systemctl
fi
for old_sudoers in /etc/sudoers.d/antixui-systemctl; do
  [[ -f "$old_sudoers" ]] && { log "旧 sudoers を削除します: $old_sudoers"; rm -f "$old_sudoers"; }
done
if [[ -f /etc/init.d/antixui ]]; then
  log "旧 sysvinit サービス (/etc/init.d/antixui) を削除します (runit 版に置き換えます)"
  /etc/init.d/antixui stop >/dev/null 2>&1 || true
  command -v update-rc.d >/dev/null 2>&1 && update-rc.d -f antixui remove >/dev/null 2>&1 || true
  rm -f /etc/init.d/antixui
fi

# --- sudoers (プライマリユーザー: UI の管理操作用にパスワードなし sudo) ---
if [[ -n "$PRIMARY_USER" ]]; then
  USER_SUDOERS="/etc/sudoers.d/${PRIMARY_USER}-nopasswd"
  log "sudoers を $PRIMARY_USER に設定 (terminal / antiX-UI 用)..."
  cat > "$USER_SUDOERS" << EOF
# Allow $PRIMARY_USER to run management commands without password (antiX-UI)
Defaults:$PRIMARY_USER env_keep += "DEBIAN_FRONTEND"
$PRIMARY_USER ALL=(ALL) NOPASSWD: ALL
EOF
  chmod 440 "$USER_SUDOERS"
  visudo -cf "$USER_SUDOERS" >/dev/null || err "sudoers ファイルが不正です ($USER_SUDOERS)"
  # 旧 antixui setup が置いた別名sudoersがあれば削除 (二重管理防止)
  rm -f "/etc/sudoers.d/${PRIMARY_USER}-antix-nopasswd" 2>/dev/null || true
fi

# --- tailscaled (runit サービスが無い場合は記事の手順で登録する) ---
if ! command -v tailscale >/dev/null 2>&1; then
  warn "Tailscale が未インストールです。インストールします..."
  curl -fsSL https://tailscale.com/install.sh | sh || warn "Tailscale のインストールに失敗しました (後で手動導入してください)"
fi
if command -v tailscaled >/dev/null 2>&1 && [[ ! -e /etc/service/tailscaled ]]; then
  log "tailscaled を runit サービスとして登録..."
  if [[ -d /etc/sv/tailscaled ]]; then
    ln -sfn /etc/sv/tailscaled /etc/service/tailscaled
  else
    mkdir -p /etc/sv/tailscaled /var/lib/tailscale
    cat > /etc/sv/tailscaled/run <<'EOF'
#!/bin/sh
exec 2>&1
mkdir -p /var/lib/tailscale /run/tailscale
exec /usr/sbin/tailscaled --state=/var/lib/tailscale/tailscaled.state --socket=/run/tailscale/tailscaled.sock >>/var/log/tailscaled.log 2>&1
EOF
    chmod 755 /etc/sv/tailscaled/run
    ln -sfn /etc/sv/tailscaled /etc/service/tailscaled
  fi
fi
if [[ -e /etc/service/tailscaled ]]; then
  SVDIR=/etc/service sv start tailscaled >/dev/null 2>&1 || true
fi

# --- デプロイ (このスクリプトのあるディレクトリからコピー) ---
# GitHub から取得せずローカルコピーで展開することで、テスト環境や
# オフライン展開でもそのまま使える。既存の venv / fleet_pins.json は保持する。
if [[ "$SRC_DIR" != "$APP_DIR" ]]; then
  log "antiX-UI を $APP_DIR へ展開中... (source: $SRC_DIR)"
  mkdir -p "$APP_DIR"
  tar -C "$SRC_DIR" \
    --exclude=venv --exclude=node_modules --exclude='*/node_modules' \
    --exclude=__pycache__ --exclude=fleet_pins.json \
    -cf - . | tar -C "$APP_DIR" -xf -
else
  info "インストール先で実行中のため、ファイルコピーはスキップします"
fi

# --- Python venv ---
# --system-site-packages: python3-dbus / python3-gi (ConnMan エージェント用) を流用する
log "Python 仮想環境をセットアップ..."
if [[ ! -d "$APP_DIR/venv" ]]; then
  python3 -m venv --system-site-packages "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

# アプリ本体はプライマリユーザー所有にする (サービスも同ユーザーで起動するため)
if [[ -n "$PRIMARY_USER" ]] && id "$PRIMARY_USER" &>/dev/null; then
  chown -R "$PRIMARY_USER:$PRIMARY_USER" "$APP_DIR"
fi

# --- runit サービス ---
log "runit サービスを作成 (/etc/sv/antixui)..."
mkdir -p /etc/sv/antixui
cat > /etc/sv/antixui/run <<EOF
#!/bin/sh
exec 2>&1
cd $APP_DIR
export HOME=$TARGET_HOME
exec setpriv --reuid=$PRIMARY_USER --regid=$PRIMARY_USER --init-groups --inh-caps=-all \\
  $APP_DIR/venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port $APP_PORT >>/var/log/antixui.log 2>&1
EOF
chmod 755 /etc/sv/antixui/run
ln -sfn /etc/sv/antixui /etc/service/antixui

# --- サービス起動 ---
if [[ "$NO_RESTART" -eq 1 ]]; then
  info "--no-restart 指定のためサービスの起動・再起動はスキップします"
else
  log "antiX-UI を起動..."
  SVDIR=/etc/service sv start antixui >/dev/null 2>&1 || SVDIR=/etc/service sv restart antixui >/dev/null 2>&1 || true
  ok=0
  for _ in $(seq 1 20); do
    if curl -fsSL -m 3 "http://127.0.0.1:$APP_PORT/api/system/info" >/dev/null 2>&1; then
      ok=1; break
    fi
    sleep 1
  done
  if [[ "$ok" -eq 1 ]]; then
    log "antiX-UI がポート $APP_PORT で稼働中 (runit service: antixui)"
  else
    err "antiX-UI が起動していません。ログを確認してください: /var/log/antixui.log"
  fi
fi

# --- 同梱アプリのソースをインストール先へ反映 ---
for bundled_app in selfcode diskmanager selfex vmmanager easylxd ventoyui; do
  sync_script="$APP_DIR/sync-${bundled_app}.sh"
  if [[ -f "$sync_script" ]]; then
    log "Syncing bundled ${bundled_app} source..."
    bash "$sync_script" || warn "${bundled_app} の同期をスキップしました (未インストールなど)"
  fi
done

# --- Tailscale serve (HTTPS 公開) ---
TS_HOSTNAME=""
if command -v tailscale >/dev/null 2>&1 && tailscale status >/dev/null 2>&1; then
  TS_HOSTNAME=$(tailscale status --json | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['Self']['DNSName'].rstrip('.'))" 2>/dev/null || echo "")
  log "Tailscale serve を設定 (HTTPS $APP_PORT)..."
  tailscale serve --bg --https $APP_PORT "http://127.0.0.1:$APP_PORT" \
    || warn "tailscale serve に失敗。手動で: tailscale serve --bg --https $APP_PORT http://127.0.0.1:$APP_PORT"
  [[ -n "$TS_HOSTNAME" ]] && info "URL: https://$TS_HOSTNAME:$APP_PORT"
else
  warn "Tailscale 未接続のため serve 設定をスキップしました。接続後に手動で設定してください:"
  warn "  tailscale serve --bg --https $APP_PORT http://127.0.0.1:$APP_PORT"
fi

echo ""
echo -e "${GREEN}============================================${NC}"
echo -e "${GREEN}  ✅ antiX-UI セットアップ完了!${NC}"
echo -e "${GREEN}============================================${NC}"
echo ""
echo -e "  ${CYAN}ローカルURL:${NC}  http://127.0.0.1:$APP_PORT"
[[ -n "$TS_HOSTNAME" ]] && echo -e "  ${CYAN}Tailscale:${NC}  https://$TS_HOSTNAME:$APP_PORT"
echo -e "  ${CYAN}サービス:${NC}    SVDIR=/etc/service sv {start|stop|restart|status} antixui"
echo -e "  ${CYAN}ログ:${NC}        /var/log/antixui.log"
echo -e "  ${CYAN}導入先:${NC}      $APP_DIR"
echo ""
echo -e "${YELLOW}⚠  初回は「アプリ/設定」から日本語入力 (IBus+Mozc) とトレイアイコン修復を実行し、再起動してください。${NC}"
echo ""
