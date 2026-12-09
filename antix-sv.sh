#!/bin/bash
# ============================================================
# antiX-UI ワンショット導入 (antiX Linux 26 / runit)
# ------------------------------------------------------------
# 使い方 (antiX インストール直後のターミナルで):
#   wget https://raw.githubusercontent.com/hirogura/antixui/main/antix-sv.sh
#   bash antix-sv.sh
#
# タイムゾーン設定・apt upgrade・Tailscale 導入/接続・
# antiX-UI リポジトリのクローン・setup.sh 実行までを自動で行います。
# ============================================================
set -euo pipefail

ask_yn() {
    local prompt="$1"
    local answer
    while true; do
        read -rp "$prompt [y/n]: " answer
        case "$answer" in
            [Yy]*) return 0 ;;
            [Nn]*) return 1 ;;
            *) echo "y か n で答えてください。" ;;
        esac
    done
}

# --- tailscaled 起動確認 (runit サービスとして登録する) ---
ensure_tailscaled() {
    if pgrep -x tailscaled >/dev/null 2>&1; then
        return 0
    fi
    if [ ! -e /etc/service/tailscaled ]; then
        echo "[info] tailscaled を runit サービスとして登録します..."
        if [ -d /etc/sv/tailscaled ]; then
            sudo ln -sfn /etc/sv/tailscaled /etc/service/tailscaled
        else
            sudo mkdir -p /etc/sv/tailscaled /var/lib/tailscale
            sudo tee /etc/sv/tailscaled/run >/dev/null <<'EOF'
#!/bin/sh
exec 2>&1
mkdir -p /var/lib/tailscale /run/tailscale
exec /usr/sbin/tailscaled --state=/var/lib/tailscale/tailscaled.state --socket=/run/tailscale/tailscaled.sock >>/var/log/tailscaled.log 2>&1
EOF
            sudo chmod 755 /etc/sv/tailscaled/run
            sudo ln -sfn /etc/sv/tailscaled /etc/service/tailscaled
        fi
    fi
    sudo env SVDIR=/etc/service sv start tailscaled >/dev/null 2>&1 || true
    local i
    for i in $(seq 1 30); do
        if [ -S /run/tailscale/tailscaled.sock ]; then
            return 0
        fi
        sleep 1
    done
    echo "[error] tailscaled の起動に失敗しました。/var/log/tailscaled.log を確認してください。" >&2
    return 1
}

# --- タイムゾーン ---
if command -v timedatectl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    sudo timedatectl set-timezone Asia/Tokyo
else
    echo "Asia/Tokyo" | sudo tee /etc/timezone >/dev/null
    sudo ln -sf /usr/share/zoneinfo/Asia/Tokyo /etc/localtime
fi

sudo apt update

# console-setup / keyboard-configuration の debconf 質問を事前回答で回避
sudo debconf-set-selections <<'EOF'
console-setup console-setup/codeset47 select Guess optimal character set
console-setup console-setup/fontface47 select Fixed
console-setup console-setup/fontsize select 16
keyboard-configuration keyboard-configuration/layout select Japanese
keyboard-configuration keyboard-configuration/layoutcode string jp
keyboard-configuration keyboard-configuration/variant select Japanese
EOF

sudo DEBIAN_FRONTEND=noninteractive apt upgrade -y
sudo apt install -y curl git

# --- Tailscale ---
if ! command -v tailscale >/dev/null 2>&1; then
    curl -fsSL https://tailscale.com/install.sh | sudo sh
fi
ensure_tailscaled

if tailscale status >/dev/null 2>&1; then
    echo "[info] Tailscale は接続済みです。"
else
    echo ""
    if ask_yn "Tailscale の authkey がありますか？"; then
        USE_TS_AUTHKEY=true
    else
        USE_TS_AUTHKEY=false
    fi
    echo ""
    if [ "$USE_TS_AUTHKEY" = true ]; then
        while true; do
            read -rsp "authkey を入力してください（tskeyから始まる文字列。入力は非表示）: " TS_AUTHKEY
            echo ""
            if [ -z "${TS_AUTHKEY:-}" ]; then
                echo "authkey が空です。もう一度入力してください。"
                continue
            fi
            if sudo tailscale up --authkey="$TS_AUTHKEY"; then
                unset TS_AUTHKEY
                break
            fi
            unset TS_AUTHKEY
            echo ""
            echo "[error] Tailscale の認証に失敗しました（authkey が無効・期限切れの可能性があります）。"
            echo "次の方法を選択してください:"
            echo "  1) 別の Tailscale Auth key を試す"
            echo "  2) 通常の Webブラウザ認証をする"
            choice=""
            while true; do
                read -rp "選択 [1/2]: " choice
                case "$choice" in
                    1|2) break ;;
                    *) echo "1 か 2 で答えてください。" ;;
                esac
            done
            if [ "$choice" = "2" ]; then
                echo "[info] Webブラウザ認証フローを開始します"
                sudo tailscale up
                break
            fi
            echo "[info] 別の authkey を入力してください"
        done
    else
        echo "[info] authkey未入力のためブラウザ認証フローを開始します"
        sudo tailscale up
    fi
fi

# --- antiX-UI リポジトリ ---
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

if [[ -d "$APP_DIR/.git" ]]; then
  echo "[info] $APP_DIR already exists, updating to latest..."
  sudo git -C "$APP_DIR" fetch origin main
  sudo git -C "$APP_DIR" reset --hard origin/main
else
  mkdir -p "$TARGET_HOME/workspace/antixui"
  sudo git clone https://github.com/hirogura/antixui.git "$APP_DIR"
fi
sudo chown -R "$PRIMARY_USER:$PRIMARY_USER" "$TARGET_HOME/workspace/antixui" 2>/dev/null || true
cd "$APP_DIR"
sudo bash setup.sh

TS_HOSTNAME=$(tailscale status --json 2>/dev/null | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['Self']['DNSName'].rstrip('.'))" 2>/dev/null || echo "")
echo ""
echo "============================================"
echo " antiX-UI の導入が完了しました"
echo "--------------------------------------------"
echo " ローカルURL : http://127.0.0.1:3355"
if [[ -n "$TS_HOSTNAME" ]]; then
  echo " TailscaleURL: https://$TS_HOSTNAME:3355"
fi
echo "--------------------------------------------"
echo " 次に antiX-UI の「アプリ/設定」から:"
echo "  - 日本語入力 (IBus+Mozc) をインストール"
echo "  - トレイアイコン修復 を実行 (apt アップデート後のアイコン消え対策)"
echo "  - 必要に応じて Google Chrome / Thunderbird / VLC 等をインストール"
echo " してから、再起動してください。"
echo "============================================"
