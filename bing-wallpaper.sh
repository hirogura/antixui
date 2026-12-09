#!/bin/bash
# ============================================================
# bing-wallpaper: Bing の今日の画像を取得し、
#                 antiX (IceWM/zzzfm) のデスクトップ壁紙に設定する (Snap 不要)
# ------------------------------------------------------------
# /etc/cron.d/bing-wallpaper から root として
#   毎日 07:30 と PC 起動時 (@reboot) に実行される。
# その日の画像を取得済みの場合はダウンロードをスキップし、
# 壁紙の再適用だけを行う (1日1回取得を保証)。
#
# 引数:
#   --force, -f  本日分を取得済みでも強制的に再取得する
#   <username>   対象ユーザー (省略時は UID>=1000 の /home 配下ユーザー)
# ============================================================
set -u

RUN_USER=""
FORCE=0
for arg in "$@"; do
    case "$arg" in
        --force|-f) FORCE=1 ;;
        *) RUN_USER="$arg" ;;
    esac
done

if [ -z "$RUN_USER" ]; then
    RUN_USER="$(getent passwd | awk -F: '$3 >= 1000 && $3 < 65540 && $6 ~ /^\/home\// {print $1; exit}')"
fi
[ -n "$RUN_USER" ] || { echo "error: 対象ユーザーを特定できません"; exit 1; }

RUN_UID="$(id -u "$RUN_USER")" || exit 1
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
[ -n "$RUN_HOME" ] || RUN_HOME="/home/$RUN_USER"

IMG_DIR="$RUN_HOME/.cache/bing-wallpaper"
IMG_FILE="$IMG_DIR/bing.jpg"
METADATA_FILE="$IMG_DIR/info.txt"
TMP_FILE="$IMG_DIR/bing.jpg.new"

# 起動直後はユーザーセッション (D-Bus) がまだ無いことがあるため、
# 壁紙設定時はこの秒数までセッションの立ち上がりを待つ。
SESSION_WAIT="${BING_WP_SESSION_WAIT:-180}"

today_jst() { TZ=Asia/Tokyo date '+%Y-%m-%d'; }

# --- antiX (IceWM/zzzfm) の壁紙に設定 ---
# cron (root) からでも使えるよう、ユーザーの X セッションに対して
# feh --bg-fill と zzzfm --set-wallpaper で適用する。
# 加えて、ログイン時に desktop-session-wallpaper が読み直す
# ~/.desktop-session/wallpaper-list.conf (現在デスクトップの行) と
# wallpaper.conf の TYPE=static も更新する。これをしないと次回ログイン時に
# 既定の壁紙で上書きされてしまう (一瞬だけ Bing 壁紙になって戻る症状)。
run_as_user() {
    if [ "$(id -u)" = "0" ]; then
        sudo -u "$RUN_USER" "$@"
    else
        "$@"
    fi
}

persist_wallpaper() {
    local conf_dir="$RUN_HOME/.desktop-session"
    local list_conf="$conf_dir/wallpaper-list.conf"
    local main_conf="$conf_dir/wallpaper.conf"
    local code="" num="0"
    [ -f "$conf_dir/desktop-code.0" ] && code="$(head -n 1 "$conf_dir/desktop-code.0" 2>/dev/null | tr -d '[:space:]')"
    if [ -z "$code" ]; then
        local im="" wm=""
        pgrep -u "$RUN_UID" -x zzzfm >/dev/null 2>&1 && im="zzz"
        pgrep -u "$RUN_UID" -x spacefm >/dev/null 2>&1 && im="space"
        pgrep -u "$RUN_UID" -x rox >/dev/null 2>&1 && im="rox"
        local w
        for w in icewm fluxbox jwm hlwm; do
            if pgrep -u "$RUN_UID" -x "$w" >/dev/null 2>&1; then wm="$w"; break; fi
        done
        if [ -n "$im" ] && [ -n "$wm" ]; then
            code="$im-$wm"
        elif [ -n "$wm" ]; then
            code="$wm"
        fi
    fi
    if [ -n "$code" ] && [ -f "$list_conf" ]; then
        if grep -q "^${code}=" "$list_conf" 2>/dev/null; then
            run_as_user sed -i "s|^${code}=.*|${code}=${IMG_FILE}|" "$list_conf" 2>/dev/null || true
        fi
        # bare な <wm>= 行 (フォールバック用) も同じ壁紙に揃える
        local wm_only="${code##*-}"
        if [ "$wm_only" != "$code" ] && grep -q "^${wm_only}=" "$list_conf" 2>/dev/null; then
            run_as_user sed -i "s|^${wm_only}=.*|${wm_only}=${IMG_FILE}|" "$list_conf" 2>/dev/null || true
        fi
    fi
    # ファイラ側の保存値も揃える (zzzfm/spacefm の session ファイル)
    local fmconf
    for fmconf in "$RUN_HOME/.config/zzzfm/session" "$RUN_HOME/.config/spacefm/session"; do
        if [ -f "$fmconf" ] && grep -q '^wallpaper=' "$fmconf" 2>/dev/null; then
            run_as_user sed -i "s|^wallpaper=.*|wallpaper=${IMG_FILE}|" "$fmconf" 2>/dev/null || true
        fi
    done
    # TYPE=random のままだとログイン時にランダム選択で上書きされるため static にする
    if [ -f "$main_conf" ] && grep -q '^TYPE=' "$main_conf" 2>/dev/null; then
        run_as_user sed -i 's|^TYPE=.*|TYPE=static|' "$main_conf" 2>/dev/null || true
    fi
}

apply_wallpaper() {
    # 永続化 (ログイン時の上書き防止) は X の有無にかかわらず行う
    persist_wallpaper
    # X ソケットが上がるまで待つ (起動直後の cron 対策)
    if [ ! -e /tmp/.X11-unix/X0 ] && [ "$SESSION_WAIT" -gt 0 ] 2>/dev/null; then
        waited=0
        while [ "$waited" -lt "$SESSION_WAIT" ]; do
            sleep 2
            waited=$((waited + 2))
            [ -e /tmp/.X11-unix/X0 ] && break
        done
    fi
    if [ ! -e /tmp/.X11-unix/X0 ]; then
        echo "warn: 画像は保存されましたが、X セッションがないため壁紙は更新されませんでした (/tmp/.X11-unix/X0 無し)"
        return 0
    fi
    local xauth="$RUN_HOME/.Xauthority"
    run_as_user env DISPLAY=:0 XAUTHORITY="$xauth" feh --bg-fill "$IMG_FILE" 2>/dev/null || true
    if pgrep -u "$RUN_UID" -x zzzfm >/dev/null 2>&1; then
        run_as_user env DISPLAY=:0 XAUTHORITY="$xauth" zzzfm --set-wallpaper "$IMG_FILE" 2>/dev/null || true
    elif pgrep -u "$RUN_UID" -x spacefm >/dev/null 2>&1; then
        run_as_user env DISPLAY=:0 XAUTHORITY="$xauth" spacefm --set-wallpaper "$IMG_FILE" 2>/dev/null || true
    fi
    echo "ok: 壁紙を更新しました (ユーザー: $RUN_USER / 画像: $IMG_FILE)"
}

mkdir -p "$IMG_DIR"

# --- 本日分を取得済みならダウンロードをスキップ ---
LAST_DATE=""
if [ -f "$METADATA_FILE" ]; then
    LAST_DATE="$(sed -n 's/^date: *\([0-9][0-9-]*\).*/\1/p' "$METADATA_FILE" | head -1)"
fi
if [ "$FORCE" -ne 1 ] && [ -s "$IMG_FILE" ] && [ "$LAST_DATE" = "$(today_jst)" ]; then
    echo "skip: 本日分 ($LAST_DATE) は取得済みのためダウンロードを省略します"
    apply_wallpaper
    exit 0
fi

# --- Bing API で今日の画像情報を取得 (起動直後のネットワーク待ちも考慮して再試行) ---
API='https://www.bing.com/HPImageArchive.aspx?format=js&idx=0&n=1&mkt=ja-JP'
JSON=""
for attempt in $(seq 1 12); do
    JSON="$(curl -fsSL --max-time 30 "$API" 2>/dev/null)" && [ -n "$JSON" ] && break
    JSON=""
    [ "$attempt" -lt 12 ] && sleep 5
done
[ -n "$JSON" ] || { echo "error: Bing API へのアクセスに失敗しました"; exit 1; }

URL="$(printf '%s' "$JSON" | sed -n 's/.*"url" *: *"\([^"]*\)".*/\1/p' | head -1)"
URLBASE="$(printf '%s' "$JSON" | sed -n 's/.*"urlbase" *: *"\([^"]*\)".*/\1/p' | head -1)"
TITLE="$(printf '%s' "$JSON" | sed -n 's/.*"title" *: *"\([^"]*\)".*/\1/p' | head -1)"
COPYRIGHT="$(printf '%s' "$JSON" | sed -n 's/.*"copyright" *: *"\([^"]*\)".*/\1/p' | head -1)"
[ -n "$URL" ] || { echo "error: 画像 URL を取得できませんでした"; exit 1; }

# --- 4K(UHD) 版を優先、失敗時は通常版にフォールバック ---
UHD_URL=""
[ -n "$URLBASE" ] && UHD_URL="https://www.bing.com${URLBASE}_UHD.jpg"

download_ok=0
if [ -n "$URLBASE" ] && curl -fsSL --max-time 120 -o "$TMP_FILE" "$UHD_URL" 2>/dev/null; then
    download_ok=1
fi
if [ "$download_ok" = 0 ]; then
    curl -fsSL --max-time 120 -o "$TMP_FILE" "https://www.bing.com${URL}" || {
        echo "error: 画像のダウンロードに失敗しました"; rm -f "$TMP_FILE"; exit 1;
    }
fi

file "$TMP_FILE" 2>/dev/null | grep -qi 'image' || { echo "error: 取得ファイルが画像ではありません"; rm -f "$TMP_FILE"; exit 1; }

mv -f "$TMP_FILE" "$IMG_FILE"
{
    printf 'date: %s\n' "$(TZ=Asia/Tokyo date '+%Y-%m-%d %H:%M')"
    printf 'title: %s\n' "$TITLE"
    printf 'copyright: %s\n' "$COPYRIGHT"
} > "$METADATA_FILE"
chown -R "$RUN_USER:$(id -g "$RUN_USER")" "$IMG_DIR" || true

apply_wallpaper
echo "title: $TITLE"
echo "copyright: $COPYRIGHT"
