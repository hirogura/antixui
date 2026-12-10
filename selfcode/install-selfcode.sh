#!/usr/bin/env bash
# ============================================================
# selfcode インストールスクリプト
#
# GitHub (https://github.com/hirogura/selfcode) からソースを取得して
# インストールします。opencode / freebuff / Antigravity CLI (agy) は
# インストール後に selfcode アプリ上からインストールしてください。
#
# antiX (runit) サービス登録と Tailscale serve 設定は自動で行われます。
#
# 使い方:
#   sudo bash install-selfcode.sh [インストール先ディレクトリ]
#
#   例:
#   sudo bash install-selfcode.sh                 # ~/workspace/selfcode/selfcode-main に導入
#   sudo bash install-selfcode.sh /srv/selfcode   # 別の場所に導入
# ============================================================
set -euo pipefail

# SELFCODE_REPO_URL でフォーク等への付け替え可（既定は本家 selfcode。CachyOS も同一スクリプトを使う）
REPO_URL="${SELFCODE_REPO_URL:-https://github.com/hirogura/selfcode.git}"
BRANCH="main"
# ubuntu-UI に同梱されたソースから導入する場合は SELFCODE_LOCAL_SRC にそのディレクトリを指定する。
# この場合は git clone せずローカルのファイルをコピーする。
LOCAL_SRC="${SELFCODE_LOCAL_SRC:-}"
# ubuntu-UI の /selfcode/ プロキシ経由で使うため、別ポート (3339) の公開は不要。
SKIP_SERVE="${SELFCODE_SKIP_SERVE:-0}"
# インストール先はプライマリユーザーのホーム配下の専用 workspace にする。
# ubuntu-UI の git ワークスペース外に置き、node_modules (約175MB) をコミットしない。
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
DEFAULT_DIR="$TARGET_HOME/workspace/selfcode/selfcode-main"
# selfcode のデータ置き場（server.js の SELFCODE_DATA_DIR 既定値と合わせる。環境変数で上書き可）
SELFCODE_DATA_DIR="${SELFCODE_DATA_DIR:-$TARGET_HOME/workspace/selfcode/data}"
SELFCODE_CONFIG_DIR="${SELFCODE_CONFIG_DIR:-$SELFCODE_DATA_DIR/config}"
# beacon.sh (Agent Beacon) のデータ置き場。BEACON_DATA_DIR 環境変数で上書き可（sudo -E で引き継ぎ）
BEACON_DATA_DIR="${BEACON_DATA_DIR:-$SELFCODE_DATA_DIR/beacon}"

# ---- 引数解析 ----
INSTALL_DIR="$DEFAULT_DIR"
FORCE=0
for arg in "$@"; do
  case "$arg" in
    -h|--help)
      echo "使い方: sudo bash install-selfcode.sh [オプション] [インストール先ディレクトリ]"
      echo "  -f, --force  ローカルの変更を破棄して強制的に最新版に更新する"
      exit 0
      ;;
    -y|--yes)
      # 確認なしで進める（このスクリプト自体に対話入力は無いため何もしない）
      ;;
    -f|--force)
      FORCE=1
      ;;
    *) INSTALL_DIR="$arg" ;;
  esac
done

# ---- 表示ヘルパー ----
info() { printf '\033[1;32m[install]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[install]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[install]\033[0m %s\n' "$*" >&2; exit 1; }

# root でなければ sudo 経由で実行する
maybe_sudo() {
  if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi
}

# sudo 経由で作成したファイル/ディレクトリは root 所有になるため、サービスを
# 実行するプライマリユーザー所有に戻す。root 所有のままだと、ユーザーで動く
# サービスが設定データの保存時に EACCES (mkdir .../data/config 等) になる。
fix_ownership() {
  local target grp
  [ -n "$PRIMARY_USER" ] || return 0
  grp="$(id -gn "$PRIMARY_USER" 2>/dev/null || echo "$PRIMARY_USER")"
  for target in "$@"; do
    if [ -e "$target" ]; then
      maybe_sudo chown -R "$PRIMARY_USER:$grp" "$target"
    fi
  done
}

# 対象の親ディレクトリの所有権だけを直す (再帰はしない)。
# 共有システムディレクトリ (例: /srv) の所有権まで変えないよう、$TARGET_HOME 配下に限る。
fix_parent_ownership() {
  local target parent grp
  [ -n "$PRIMARY_USER" ] || return 0
  grp="$(id -gn "$PRIMARY_USER" 2>/dev/null || echo "$PRIMARY_USER")"
  for target in "$@"; do
    parent="$(dirname "$target")"
    case "$parent" in
      "$TARGET_HOME"/*)
        if [ -e "$parent" ]; then
          maybe_sudo chown "$PRIMARY_USER:$grp" "$parent"
        fi
        ;;
    esac
  done
}

# ---- 前提条件チェック（Ubuntu/Debian と Arch/CachyOS を自動判別） ----
pkg_install_hint() {
  if command -v pacman >/dev/null 2>&1; then
    echo "sudo pacman -S --needed --noconfirm git curl nodejs npm"
  elif command -v apt-get >/dev/null 2>&1; then
    echo "sudo apt-get install -y git curl nodejs npm"
  else
    echo "パッケージマネージャで git / curl / nodejs / npm をインストール"
  fi
}
# ---- 足りない前提パッケージの自動インストール ----
# Debian/Ubuntu 系では eatmydata が使えれば apt の fsync 待ちが消え、
# 大量の .deb 展開 (node 関連パッケージなど) が大幅に速くなる。
MISSING=""
for cmd in git curl node npm python3 make gcc; do
  command -v "$cmd" >/dev/null 2>&1 || MISSING="$MISSING $cmd"
done
if [ -n "$MISSING" ]; then
  map_pkgs() {
    PKGS=""
    for cmd in $MISSING; do
      case "$cmd" in
        node) PKGS="$PKGS nodejs" ;;
        make|gcc) PKGS="$PKGS $1" ;;
        *) PKGS="$PKGS $cmd" ;;
      esac
    done
  }
  if command -v apt-get >/dev/null 2>&1; then
    map_pkgs build-essential
    info "不足している依存パッケージをインストール中:$PKGS"
    command -v eatmydata >/dev/null 2>&1 || maybe_sudo apt-get install -y eatmydata >/dev/null
    if command -v eatmydata >/dev/null 2>&1; then
      maybe_sudo eatmydata apt-get install -y $PKGS
    else
      maybe_sudo apt-get install -y $PKGS
    fi
  elif command -v pacman >/dev/null 2>&1; then
    map_pkgs base-devel
    info "不足している依存パッケージをインストール中:$PKGS"
    maybe_sudo pacman -S --needed --noconfirm $PKGS
  else
    die "不足コマンド:$MISSING 先にインストールしてください (例: $(pkg_install_hint))"
  fi
fi

NODE_MAJOR="$(node -e 'console.log(process.versions.node.split(".")[0])')"
if [ "$NODE_MAJOR" -lt 18 ]; then
  die "Node.js 18 以上が必要です (現在: $(node --version))"
fi

info "インストール先: $INSTALL_DIR"
if [ -n "$LOCAL_SRC" ]; then
  info "ソース: ローカル同梱 ($LOCAL_SRC)"
else
  info "リポジトリ: $REPO_URL"
fi

# ---- ソース取得（同梱ソースのコピー、またはリポジトリから取得） ----
if [ -n "$LOCAL_SRC" ]; then
  [ -f "$LOCAL_SRC/server.js" ] || die "同梱ソースが見つかりません: $LOCAL_SRC"
  maybe_sudo mkdir -p "$INSTALL_DIR"
  maybe_sudo cp -a "$LOCAL_SRC/." "$INSTALL_DIR/"
elif [ -d "$INSTALL_DIR/.git" ]; then
  warn "$INSTALL_DIR に既存のクローンがあります。最新版に更新します。"
  git -C "$INSTALL_DIR" fetch origin "$BRANCH"
  git -C "$INSTALL_DIR" checkout "$BRANCH"
  if [ "$FORCE" -eq 1 ]; then
    warn "--force 指定のためローカルの変更を破棄して最新版に合わせます。"
    git -C "$INSTALL_DIR" reset --hard "origin/$BRANCH"
  else
    git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
  fi
else
  maybe_sudo mkdir -p "$(dirname "$INSTALL_DIR")"
  maybe_sudo git clone --branch "$BRANCH" --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

# ---- 依存関係のインストール ----
info "npm install を実行中..."
maybe_sudo sh -c "cd '$INSTALL_DIR' && npm install --no-audit --no-fund"

# ---- node-pty ネイティブモジュールのビルド確認 ----
# npm 12 以降はインストールスクリプトが既定でブロックされるため、node-pty の
# ビルド (node-gyp rebuild) がスキップされて起動時に落ちることがある。
# package.json の allowScripts で許可済みだが、念のため明示的に承認・再ビルドする
# (古い npm には install-scripts サブコマンドが無いためガードする)。
# pty.node が既にあれば node-gyp の再コンパイルを飛ばして更新を高速化する
if [ -f "$INSTALL_DIR/node_modules/node-pty/build/Release/pty.node" ]; then
  info "node-pty は既にビルド済みのため再ビルドをスキップします"
else
  if (maybe_sudo sh -c "cd '$INSTALL_DIR' && npm install-scripts --help >/dev/null 2>&1"); then
    info "node-pty のインストールスクリプトを承認・再ビルド中..."
    maybe_sudo sh -c "cd '$INSTALL_DIR' && npm install-scripts approve node-pty >/dev/null && npm rebuild node-pty --no-audit --no-fund"
  else
    maybe_sudo sh -c "cd '$INSTALL_DIR' && npm rebuild node-pty --no-audit --no-fund"
  fi
fi
# ビルド成果物が無ければここで失敗させる (起動時の分かりにくいクラッシュを防ぐ)
if [ ! -f "$INSTALL_DIR/node_modules/node-pty/build/Release/pty.node" ]; then
  die "node-pty のビルドに失敗しました。ビルドツール (base-devel / build-essential, python3) を確認して再実行してください"
fi

# ---- データ置き場の準備（サービス起動前に作成する） ----
# beacon.sh (Agent Beacon) のデータ置き場と selfcode 自身の設定データ置き場。
# beacon CLI 自体は selfcode アプリ上の「AI設定 → beacon.sh」カードからオンデマンドで
# インストールできるため、ここでは収集データの置き場作成と環境変数の永続化のみ行う。
# サービス起動後に作成すると、起動直後の保存処理と競合して root 所有ディレクトリを
# 作ってしまうため、必ずサービス登録・起動より前に行う。
maybe_sudo mkdir -p "$BEACON_DATA_DIR" "$SELFCODE_CONFIG_DIR"
info "beacon.sh データ置き場を確保しました: $BEACON_DATA_DIR"
info "selfcode 設定データ置き場を確保しました: $SELFCODE_CONFIG_DIR"
# /etc/environment に永続化（systemd / シェルの両方で BEACON_DATA_DIR を参照できるようにする）
if [ -d /etc ]; then
  if grep -q '^BEACON_DATA_DIR=' /etc/environment 2>/dev/null; then
    info "BEACON_DATA_DIR を /etc/environment で更新中..."
    maybe_sudo sed -i "s|^BEACON_DATA_DIR=.*|BEACON_DATA_DIR=$BEACON_DATA_DIR|" /etc/environment
  else
    info "BEACON_DATA_DIR を /etc/environment に永続化中..."
    maybe_sudo sh -c "printf 'BEACON_DATA_DIR=%s\n' '$BEACON_DATA_DIR' >> /etc/environment"
  fi
fi

# ---- 所有権をプライマリユーザーに戻す ----
# clone / コピー / npm install / mkdir を sudo で行うため、インストール先も
# データ置き場も root 所有になりがちである。サービスはプライマリユーザーで
# 動く (runit の setpriv 参照) ため root 所有のままだと設定・メモ等の保存時に
# EACCES: permission denied, mkdir '.../data/config' となる。
# 既存の root 所有データがある環境でも、再実行すればここでまとめて直る。
fix_ownership "$INSTALL_DIR" "$SELFCODE_DATA_DIR" "$SELFCODE_CONFIG_DIR" "$BEACON_DATA_DIR"
fix_parent_ownership "$INSTALL_DIR" "$SELFCODE_DATA_DIR"

# ---- runit サービス登録（自動 / antiX） ----
# systemd ユニット (selfcode.service) の代わりに /etc/sv/selfcode/run を生成し、
# /etc/service/selfcode へリンクする。起動ユーザーはプライマリユーザー。
# (このスクリプトが非 root で実行された場合は sudo 経由で登録する)
register_selfcode_runit() {
  local node_bin beacon_dir config_dir data_dir
  node_bin="$(command -v node)"
  beacon_dir="$BEACON_DATA_DIR"
  config_dir="$SELFCODE_CONFIG_DIR"
  data_dir="$SELFCODE_DATA_DIR"
  info "runit サービス (selfcode) を登録中..."
  maybe_sudo mkdir -p /etc/sv/selfcode
  maybe_sudo tee /etc/sv/selfcode/run >/dev/null <<EOF
#!/bin/sh
exec 2>&1
cd "$INSTALL_DIR"
export HOME="$TARGET_HOME"
export PORT=3339
export HOST=127.0.0.1
export BEACON_DATA_DIR="$beacon_dir"
export SELFCODE_DATA_DIR="$data_dir"
export SELFCODE_CONFIG_DIR="$config_dir"
exec setpriv --reuid=$PRIMARY_USER --regid=$PRIMARY_USER --init-groups --inh-caps=-all \
  "$node_bin" "$INSTALL_DIR/server.js" >>/var/log/selfcode.log 2>&1
EOF
  maybe_sudo chmod 755 /etc/sv/selfcode/run
  maybe_sudo ln -sfn /etc/sv/selfcode /etc/service/selfcode
for _i in $(seq 1 15); do [ -e "/etc/service/selfcode/supervise/ok" ] && break; sleep 1; done
  SVDIR=/etc/service sv start selfcode >/dev/null 2>&1 \
    || maybe_sudo env SVDIR=/etc/service sv restart selfcode >/dev/null 2>&1 || true
  info "selfcode サービスを起動しました (SVDIR=/etc/service sv status selfcode)"
}
if [ -d /etc/sv ] && command -v sv >/dev/null 2>&1; then
  register_selfcode_runit
else
  warn "runit (/etc/sv) が見つかりません。手動起動は README.md を参照してください。"
fi

# ---- Tailscale serve（自動設定。ubuntu-UI 経由では不要なためスキップ可） ----
TAILNET_URL=""
if [ "$SKIP_SERVE" != "1" ] && command -v tailscale >/dev/null 2>&1 && tailscale status >/dev/null 2>&1; then
  TAILNET_DNS=""
  TS_JSON="$(tailscale status --json 2>/dev/null || true)"
  if [ -n "$TS_JSON" ]; then
    TAILNET_DNS="$(printf '%s' "$TS_JSON" | node -e 'let d="";process.stdin.on("data",c=>d+=c);process.stdin.on("end",()=>{try{const j=JSON.parse(d);const n=(j.Self&&j.Self.DNSName)||"";console.log(n.replace(/\.$/,""))}catch{}})')"
  fi
  if [ -n "$TAILNET_DNS" ]; then
    info "Tailscale serve を設定中..."
    if tailscale serve --bg --https=3339 http://127.0.0.1:3339 2>/dev/null; then
      TAILNET_URL="https://$TAILNET_DNS:3339"
      info "Tailscale serve を設定しました: $TAILNET_URL"
    else
      warn "tailscale serve の設定に失敗しました。次を実行してください: sudo tailscale serve --bg --https=3339 http://127.0.0.1:3339"
    fi
  else
    warn "Tailnet アドレスを取得できませんでした。serve 設定は手動で行ってください。"
  fi
else
  warn "Tailscale が見つかりません。tailscale serve 設定は手動で行ってください。"
fi

# ---- 完了表示 ----
if [ -n "$TAILNET_URL" ]; then
  BROWSER_LINE=" ブラウザ       : $TAILNET_URL"
  SCOPE_LINE=" 公開範囲       : Tailnet 内のみ（LAN 非公開・https）"
  SERVE_HINT=""
elif [ "$SKIP_SERVE" = "1" ]; then
  BROWSER_LINE=" ブラウザ       : ubuntu-UI の右ペイン (selfcode タブ) から利用"
  SCOPE_LINE=" 公開範囲       : ubuntu-UI と同じポート経由（別ポートの公開なし）"
  SERVE_HINT=""
else
  BROWSER_LINE=" ブラウザ       : http://localhost:3339"
  SCOPE_LINE=" 公開範囲       : このマシンのみ（Tailscale serve 未設定）"
  SERVE_HINT=" Tailnet 公開   : sudo tailscale serve --bg --https=3339 http://127.0.0.1:3339"
fi
cat <<EOF

============================================
 selfcode のインストールが完了しました
--------------------------------------------
 インストール先 : $INSTALL_DIR
 ポート         : 3339 (PORT 環境変数で変更可)
$BROWSER_LINE
$SCOPE_LINE$SERVE_HINT
 beacon データ  : $BEACON_DATA_DIR (BEACON_DATA_DIR)
 設定データ     : $SELFCODE_CONFIG_DIR (SELFCODE_CONFIG_DIR)

 ログ           : /var/log/selfcode.log
 停止/再起動    : sudo env SVDIR=/etc/service sv stop|restart selfcode
 アンインストール: README.md の「アンインストール」を参照
============================================
EOF
