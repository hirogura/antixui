#!/bin/bash
# ============================================================
#  トレイアイコン修復スクリプト (ibus / volumeicon)
#  antiX (desktop-session / IceWM 等) 向け
#  ※ sudo は使わず、通常ユーザーで実行してください。
# ============================================================

set -u

STARTUP_FILE="$HOME/.desktop-session/startup"
MODE="both"
for arg in "$@"; do
    case "$arg" in
        --no-restore)    MODE="patch" ;;
        --restore-only)  MODE="restore" ;;
        -h|--help)       sed -n '2,/^set -u/{/^#/p}' "$0"; exit 0 ;;
        *) echo "不明なオプション: $arg (--no-restore / --restore-only のみ)" >&2; exit 2 ;;
    esac
done

if [ "$(id -u)" -eq 0 ]; then
    echo "エラー: sudo しないで、通常ユーザーで実行してください (修正先は \$HOME です)。" >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# 現在のセッションの復旧
# ---------------------------------------------------------------------------
restore_session() {
    local uid socket svc=""
    uid="$(id -u)"
    socket="/run/user/$uid/bus"
    echo "== 現在のセッションを復旧します =="

    local d
    for d in "$HOME/.runit/service/dbus-session" "$HOME/.config/service/dbus-session"; do
        if [ -d "$d" ]; then svc="$d"; break; fi
    done
    if [ -n "$svc" ]; then
        sv up "$svc" 2>/dev/null || true
        local i
        for i in $(seq 1 20); do
            [ -S "$socket" ] && break
            sleep 0.5
        done
        sv status "$svc" 2>&1 || true
    else
        echo "dbus-session ユーザーサービスが見つかりません (旧方式の環境?)。スキップします。"
    fi
    if [ -S "$socket" ]; then
        export DBUS_SESSION_BUS_ADDRESS="unix:path=$socket"
    fi

    if [ -z "${DISPLAY:-}" ]; then
        echo "DISPLAY が未設定のため GUI アプリの起動はスキップします。"
        echo "(デスクトップ上のターミナルから実行してください)"
        return 0
    fi
    : "${XDG_RUNTIME_DIR:=/run/user/$uid}"
    export XDG_RUNTIME_DIR

    mkdir -p "$HOME/.cache"

    # ibus (言語アイコン)
    if command -v ibus-daemon >/dev/null 2>&1; then
        if pgrep -u "$uid" -x ibus-daemon >/dev/null 2>&1; then
            echo "ibus-daemon は起動中です"
        else
            ibus-daemon -drx >/dev/null 2>&1 || true
            echo "ibus-daemon を起動しました"
        fi
    fi

    # wireplumber (pipewire のセッションマネージャ。これが無いと Master が現れない)
    if pgrep -u "$uid" -x pipewire >/dev/null 2>&1 && ! pgrep -u "$uid" -x wireplumber >/dev/null 2>&1 \
       && command -v wireplumber >/dev/null 2>&1; then
        (setsid wireplumber >"$HOME/.cache/fix-tray-wireplumber.log" 2>&1 &)
        echo "wireplumber を起動しました"
    fi

    # volumeicon (スピーカーアイコン)
    if command -v volumeicon >/dev/null 2>&1 && ! pgrep -u "$uid" -x volumeicon >/dev/null 2>&1; then
        if command -v amixer >/dev/null 2>&1; then
            local i
            for i in $(seq 1 20); do
                amixer -D default scontrols 2>/dev/null | grep -q "Simple mixer control 'Master'" && break
                sleep 0.5
            done
        fi
        (setsid volumeicon >"$HOME/.cache/fix-tray-volumeicon.log" 2>&1 &)
        echo "volumeicon を起動しました"
    fi

    sleep 2
    echo "-- 状態 --"
    pgrep -u "$uid" -a -x ibus-daemon 2>/dev/null || true
    pgrep -u "$uid" -a -x wireplumber 2>/dev/null || true
    pgrep -u "$uid" -a -x volumeicon 2>/dev/null || true
    if pgrep -u "$uid" -x ibus-daemon >/dev/null 2>&1; then
        echo "ibus engine: $(timeout 5 ibus engine 2>/dev/null || echo 不明)"
    fi
}

# ---------------------------------------------------------------------------
# ~/.desktop-session/startup の修正
# ---------------------------------------------------------------------------
patch_startup() {
    if [ ! -f "$STARTUP_FILE" ]; then
        echo "エラー: $STARTUP_FILE がありません。" >&2
        echo "このスクリプトは desktop-session (IceWM 等) の環境用です。" >&2
        return 1
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        echo "エラー: python3 が必要です。" >&2
        return 1
    fi

    local tmpdir backup
    tmpdir="$(mktemp -d)"
    backup="$STARTUP_FILE.bak-$(date +%Y%m%d-%H%M%S)-trayfix"
    cp -a "$STARTUP_FILE" "$backup"
    echo "バックアップ: $backup"

    # 挿入する管理ブロック (startup 内に埋め込まれる)
    cat >"$tmpdir/block" <<'BLOCK_EOF'
# --- tray-icons-fix managed block ---
# turnstile/suss が /etc/user_session.d/runit-user-session.sh をログイン時に
# 実行するため、通常は runsvdir が起動済み。ここで無条件に user-session.sh を
# 読み込むと二重実行になり、2回目終了時の trap (sv stop) が全ユーザー
# サービスを止めてしまう (D-Bus 停止 -> ibus/wireplumber/volumeicon 失敗)。
_dbuslog="$HOME/.desktop-session/startup-dbus.log"
echo "$(date '+%F %T') startup: runsvdir=$(pgrep -u "$(id -u)" -x runsvdir | tr '\n' ',')" >> "$_dbuslog" 2>/dev/null
if ! pgrep -u "$(id -u)" -x runsvdir >/dev/null 2>&1; then
    if [ -x /usr/lib/init-diversity/user-session.sh ]; then
        echo "$(date '+%F %T') startup: sourcing init-diversity user-session.sh" >> "$_dbuslog" 2>/dev/null
        . /usr/lib/init-diversity/user-session.sh
    fi
fi
# セッション D-Bus が実際に上がるまで待つ。ログアウト時の trap で
# "want down" 状態が残っているとサービスが起動しないため sv up を繰り返す。
_dbussvc=""
[ -d "$HOME/.runit/service/dbus-session" ] && _dbussvc="$HOME/.runit/service/dbus-session"
[ -z "$_dbussvc" ] && [ -d "$HOME/.config/service/dbus-session" ] && _dbussvc="$HOME/.config/service/dbus-session"
if [ -n "$_dbussvc" ]; then
    _ok=0
    for _i in $(seq 1 40); do
        if [ -S "/run/user/$(id -u)/bus" ]; then
            _ok=$((_ok + 1))
            [ "$_ok" -ge 3 ] && break
        else
            _ok=0
            sv up "$_dbussvc" 2>/dev/null
        fi
        sleep 0.5
    done
    echo "$(date '+%F %T') startup: dbus loop done ok=$_ok socket=$(test -S /run/user/$(id -u)/bus && echo yes || echo no) status=$(sv status "$_dbussvc" 2>&1)" >> "$_dbuslog" 2>/dev/null
fi
# --- tray-icons-fix managed block end ---
BLOCK_EOF

    cat >"$tmpdir/volblock" <<'VOL_EOF'
# tray-icons-fix: volumeicon
(
    for _i in $(seq 1 30); do
        amixer -D default scontrols 2>/dev/null | grep -q "Simple mixer control 'Master'" && break
        sleep 0.5
    done
    volumeicon
) &
VOL_EOF

    if ! python3 - "$STARTUP_FILE" "$tmpdir/block" "$tmpdir/volblock" <<'PYEOF'
import pathlib, re, sys

path = pathlib.Path(sys.argv[1])
block = pathlib.Path(sys.argv[2]).read_text().rstrip("\n") + "\n"
volblock = pathlib.Path(sys.argv[3]).read_text().rstrip("\n") + "\n"
text = path.read_text()
orig = text

BEGIN = "# --- tray-icons-fix managed block ---"
END = "# --- tray-icons-fix managed block end ---"
VOLMARK = "# tray-icons-fix: volumeicon"
PLACEHOLDER = "\x00MANAGEDBLOCK\x00"

# 手動修正版 (マーカー無しだが修正済み) は変更しない
if BEGIN not in text and "startup-dbus.log" in text and "runsvdir" in text \
   and "pgrep" in text and "Simple mixer control 'Master'" in text:
    print("既に修正済みのため startup は変更しません")
    sys.exit(0)

# 管理ブロックを退避 (中にある sourcing 条件文を誤って消さないため)
if BEGIN in text:
    m = re.search(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n", text, flags=re.S)
    if m:
        text = text[:m.start()] + PLACEHOLDER + text[m.end():]

# 無条件の user-session.sh 読み込みを除去
text = re.sub(
    r'(?m)^[ \t]*if \[ -x /usr/lib/init-diversity/user-session\.sh \]; then\n'
    r'[ \t]*\.\s+/usr/lib/init-diversity/user-session\.sh[^\n]*\n[ \t]*fi[ \t]*\n',
    "", text)
text = re.sub(
    r'(?m)^[ \t]*\.\s+/usr/lib/init-diversity/user-session\.sh[^\n]*\n', "", text)

# volumeicon: sleep して起動する行を Master 待ちに置換
vol_pending = False
if VOLMARK not in text:
    sleepvol = r'(?m)^[ \t]*sleep\s+\S+\s*&&\s*volumeicon\b[^\n]*\n'
    volline = r'(?m)^[ \t]*volumeicon\b[^\n]*\n'
    if re.search(sleepvol, text):
        text = re.sub(sleepvol, lambda m: volblock, text, count=1)
    elif re.search(volline, text):
        text = re.sub(volline, lambda m: volblock, text, count=1)
    else:
        vol_pending = True

# 管理ブロックの挿入 (既存の場合は置換)
if PLACEHOLDER in text:
    text = text.replace(PLACEHOLDER, block, 1)
else:
    inserted = False
    # 1) pipewire & の直前
    m = re.search(r'(?m)^[ \t]*pipewire[ \t]*&\n', text)
    if m:
        text = text[:m.start()] + block + text[m.start():]
        inserted = True
        if vol_pending:
            m2 = re.search(r'(?m)^[ \t]*pipewire[ \t]*&\n', text)
            text = text[:m2.end()] + volblock + text[m2.end():]
            vol_pending = False
    # 2) pulseaudio のコメントの直前
    if not inserted:
        m = re.search(r'(?m)^.*pulseaudio.*\n', text)
        if m:
            text = text[:m.start()] + block + text[m.start():]
            inserted = True
    # 3) AFTER_SCALE_INFO の直後
    if not inserted:
        m = re.search(r'(?m)^.*AFTER_SCALE_INFO.*\n', text)
        if m:
            text = text[:m.end()] + block + text[m.end():]
            inserted = True
    # 4) シェバンの直後
    if not inserted:
        m = re.search(r'(?m)^#!.*\n', text)
        if m:
            text = text[:m.end()] + block + text[m.end():]
        else:
            text = block + text
        inserted = True
    if vol_pending:
        # pipewire が無い環境: 管理ブロックの直後に入れる
        idx = text.find(block)
        if idx >= 0:
            pos = idx + len(block)
            text = text[:pos] + volblock + text[pos:]
        vol_pending = False

if text != orig:
    path.write_text(text)
    print("startup を修正しました")
else:
    print("startup に変更はありません (修正済み)")
PYEOF
    then
        echo "エラー: startup の修正に失敗しました。バックアップから復旧してください: $backup" >&2
        rm -rf "$tmpdir"
        return 1
    fi
    rm -rf "$tmpdir"

    # 構文チェック。失敗したらバックアップに戻す
    if ! bash -n "$STARTUP_FILE" 2>/dev/null; then
        echo "エラー: 修正後の startup に構文エラーがあるため、バックアップに戻します。" >&2
        cp -a "$backup" "$STARTUP_FILE"
        return 1
    fi

    echo "-- 差分 (バックアップとの差分、先頭 120行) --"
    diff -u "$backup" "$STARTUP_FILE" | head -n 120 || true

    # ibus-daemon の行が無い場合の警告
    # (ibus を設定済み (GTK_IM_MODULE=ibus または ~/.config/ibus あり) なのに
    #  startup に ibus-daemon が無い環境では、末尾に1行追加が必要)
    if ! grep -q 'ibus-daemon' "$STARTUP_FILE" && command -v ibus-daemon >/dev/null 2>&1; then
        if grep -q 'GTK_IM_MODULE=ibus' "$HOME/.desktop-session/desktop-session.conf" 2>/dev/null \
           || [ -d "$HOME/.config/ibus" ]; then
            echo "ibus-daemon -drx" >> "$STARTUP_FILE"
            echo "注意: ibus-daemon の行が無かったため startup の末尾に追加しました"
        else
            echo "注意: startup に ibus-daemon の行がありません。" >&2
            echo "      ibus を使う環境では末尾に 'ibus-daemon -drx' の追加が必要です。" >&2
        fi
    fi
}

case "$MODE" in
    both)    patch_startup || exit 1; restore_session ;;
    patch)   patch_startup || exit 1 ;;
    restore) restore_session ;;
esac

echo "完了。次回のログイン (再起動/再ログイン) でも両アイコンが出ることを確認してください。"
echo "ログイン時の診断ログ: $HOME/.desktop-session/startup-dbus.log"
