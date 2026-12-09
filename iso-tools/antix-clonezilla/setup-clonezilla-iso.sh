#!/usr/bin/env bash
#
# setup-clonezilla-iso.sh - Clonezilla Live ISO ループバックブートの準備
#
#   sudo ./setup-clonezilla-iso.sh           # 準備を実行
#   sudo ./setup-clonezilla-iso.sh --download-latest
#                                              # 最新版ISOを /iso へダウンロードして使う
#   sudo ./setup-clonezilla-iso.sh --show    # 検出結果だけ表示 (変更しない)
#   sudo ./setup-clonezilla-iso.sh --uninstall
#
# 行うこと:
#   1. /iso 配下の Clonezilla Live ISO を検出する。見つからなければ
#      SourceForge から最新版を /iso へダウンロードする
#      (--download-latest: 既存ISOがあっても最新版をダウンロードして使う)
#      名前が clonezilla-live-*.iso でないISOは自動で改名する
#   2. ISO を読み取り専用で検証する (live/vmlinuz 等の存在)
#   3. clonezilla-auto.sh を /usr/local/sbin/clonezilla-backup および
#      clonezilla-restore として設置する
#   4. GRUB メニューに手動起動用エントリを追加する
#   5. デスクトップに「バックアップ」「復元」ショートカットを作成する
#      (クリックするとターミナルが開いて各ヘルパーが実行される)
#   6. update-grub する
#
# 前提: /iso パーティションが作成・マウント済みであること。
# ISOファイルは /iso 直下に置くか、ダウンロードに任せてください。
# 環境変数 CLONEZILLA_VERSION を指定するとそのバージョンをダウンロードします。
#
set -euo pipefail
export LC_ALL=C

ISO_MOUNT="${ISO_MOUNT:-/iso}"
IMAGE_PREFIX="${IMAGE_PREFIX:-antix}"
GRUB_CUSTOM="/etc/grub.d/40_custom"
GRUB_DEFAULT_FILE="/etc/default/grub"
GRUB_BACKUP_DIR="/root/grub-backups"
MANUAL_BEGIN="# BEGIN antix-clonezilla-manual"
MANUAL_END="# END antix-clonezilla-manual"
MANUAL_LABEL="Clonezilla Live (iso loopback)"
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
SF_BASE="https://sourceforge.net/projects/clonezilla/files/clonezilla_live_stable"
DOWNLOAD_LATEST=0

die() { echo "エラー: $*" >&2; exit 1; }
plain_dev() { printf '%s' "$1" | sed 's/\[[^]]*\]$//'; }

usage() {
    cat <<'EOF'
使い方:
    sudo ./setup-clonezilla-iso.sh [--download-latest]
    sudo ./setup-clonezilla-iso.sh --show
    sudo ./setup-clonezilla-iso.sh --uninstall

オプション:
    --download-latest   SourceForgeから最新版ISOを /iso へダウンロードする
                        (ISOが見つからない場合は自動でダウンロードします)
    --show              検出結果だけ表示する (変更しない)
    --uninstall         GRUBエントリとヘルパーを削除する (ISOファイルは残します)
    -h, --help          この表示

環境変数:
    CLONEZILLA_VERSION   ダウンロードするバージョン (既定: 最新版)
    ISO_MOUNT            ISOパーティションのマウントポイント (既定: /iso)
    IMAGE_PREFIX         バックアップイメージの接頭辞 (既定: antix)
EOF
}

# ---------- SourceForge から最新版を取得 ----------
sf_list_names() {
    # $1=url (ディレクトリ一覧) -> "名前 d|f" 行を出力する
    curl -fsSL -m 60 -A "antix-clonezilla-setup" "$1" | python3 -c '
import sys, re, json
html = sys.stdin.read()
m = re.search(r"net\.sf\.files\s*=\s*(\{.*?\});", html, re.S)
if not m:
    sys.exit(1)
data = json.loads(m.group(1))
for name, info in data.items():
    t = info.get("type")
    if t == "d" and re.match(r"^\d+\.\d+", name):
        print(name, "d")
    elif t == "f" and name.lower().endswith(".iso"):
        print(name, "f")
'
}

latest_clonezilla_version() {
    sf_list_names "$SF_BASE" | awk '$2 == "d" {print $1}' | sort -Vr | head -n 1
}

iso_filename_for_version() {
    # $1=version -> amd64 ISO ファイル名 (無ければ空)
    local ver="$1" exact="clonezilla-live-${ver}-amd64.iso"
    local names
    names=$(sf_list_names "${SF_BASE}/${ver}" | awk '$2 == "f" {print $1}')
    if printf '%s\n' "$names" | grep -qx "${exact}"; then
        printf '%s' "$exact"
        return 0
    fi
    printf '%s\n' "$names" | grep -E 'amd64\.iso$' | sort | tail -n 1
}

download_latest_iso() {
    command -v curl >/dev/null 2>&1 || die "curl がありません (apt install -y curl で入れてください)"
    command -v python3 >/dev/null 2>&1 || die "python3 がありません (apt install -y python3 で入れてください)"
    if ! command -v wget >/dev/null 2>&1; then
        echo "==> wget をインストールします..."
        apt-get update && apt-get install -y wget >/dev/null || die "wget のインストールに失敗しました"
    fi
    local ver="${CLONEZILLA_VERSION:-}"
    if [[ -z "$ver" ]]; then
        echo "==> SourceForge から最新バージョンを確認中..."
        ver=$(latest_clonezilla_version || true)
    fi
    [[ -n "$ver" ]] || die "最新バージョンを取得できませんでした (ネットワーク確認、または CLONEZILLA_VERSION=3.x.x-x を指定してください)"
    echo "==> Clonezilla Live ${ver} を確認しました"

    local fname dest url part
    fname=$(iso_filename_for_version "$ver" || true)
    [[ -n "$fname" ]] || die "バージョン ${ver} のISOファイル一覧を取得できませんでした"
    dest="${ISO_MOUNT}/${fname}"
    if [[ -f "$dest" ]]; then
        echo "==> ${dest} は既に存在します (ダウンロードをスキップします)"
        ISO_FILE="$dest"
        return 0
    fi
    url="${SF_BASE}/${ver}/${fname}/download"
    part="${dest}.part"
    echo "==> ダウンロード中: ${url}"
    echo "==> 保存先: ${dest}"
    rm -f "$part"
    if ! wget --progress=bar:force -O "$part" "$url"; then
        rm -f "$part"
        die "ダウンロードに失敗しました"
    fi
    if ! file -b "$part" 2>/dev/null | grep -q 'ISO 9660'; then
        rm -f "$part"
        die "ダウンロードしたファイルがISOイメージではありません"
    fi
    mv "$part" "$dest"
    ISO_FILE="$dest"
    echo "==> ダウンロード完了: ${dest}"
}

# ---------- ISO 検出 ----------
ISO_FILE="" ISO_PART_DEV="" ISO_PART_UUID="" GRUB_ISO_PATH=""
detect_iso() {
    # 変更なしで検出だけ行う (root不要の範囲で表示用にも使う)
    ISO_PART_DEV=""
    if mountpoint -q "$ISO_MOUNT" 2>/dev/null; then
        ISO_PART_DEV=$(plain_dev "$(findmnt -n -o SOURCE --target "$ISO_MOUNT" 2>/dev/null | head -1 || true)")
    else
        ISO_PART_DEV=$(awk -v m="$ISO_MOUNT" '$2 == m && $1 ~ /^UUID=/ {print $1; exit}' /etc/fstab 2>/dev/null || true)
        if [[ "$ISO_PART_DEV" == UUID=* ]]; then
            ISO_PART_DEV=$(blkid -U "${ISO_PART_DEV#UUID=}" 2>/dev/null || true)
        fi
    fi
    [[ -n "$ISO_PART_DEV" ]] && ISO_PART_UUID=$(blkid -s UUID -o value "$ISO_PART_DEV" 2>/dev/null || true)

    ISO_FILE=""
    if mountpoint -q "$ISO_MOUNT" 2>/dev/null; then
        local f
        # 複数ある場合は更新日時が最新のものを採用する
        ISO_FILE=$(find "$ISO_MOUNT" -maxdepth 1 -type f -name 'clonezilla-live-*.iso' \
            -printf '%T@\t%p\n' 2>/dev/null | sort -n | tail -n 1 | cut -f2-)
        if [[ -z "$ISO_FILE" ]]; then
            # clonezilla-live-*.iso 以外の名前 (例: download, *.iso) から
            # ISO9660 のものを探す (新しい順に1つ採用)
            ISO_FILE=""
            while IFS= read -r f; do
                [[ -n "$f" ]] || continue
                if file -b "$f" 2>/dev/null | grep -q 'ISO 9660'; then
                    ISO_FILE="$f"
                    break
                fi
            done < <(find "$ISO_MOUNT" -maxdepth 1 -type f \( -name '*.iso' -o -name 'download' \) \
                -printf '%T@\t%p\n' 2>/dev/null | sort -nr | cut -f2-)
        fi
    fi

    if [[ -n "$ISO_FILE" && -n "$ISO_PART_DEV" ]]; then
        local iso_mnt=""
        iso_mnt=$(findmnt -n -o TARGET --source "$ISO_PART_DEV" 2>/dev/null | head -1 || true)
        iso_mnt=${iso_mnt:-$ISO_MOUNT}
        case "$ISO_FILE" in
            "$iso_mnt"/*) GRUB_ISO_PATH="/${ISO_FILE#"$iso_mnt"/}" ;;
        esac
    fi
}

show_info() {
    detect_iso
    echo "===== 検出結果 ====="
    echo "ISOマウント (${ISO_MOUNT}): ${ISO_PART_DEV:-不明} UUID=${ISO_PART_UUID:-不明}"
    echo "Clonezilla ISO:            ${ISO_FILE:-見つかりません}"
    local latest_hint=""
    if command -v curl >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
        latest_hint=$(latest_clonezilla_version 2>/dev/null || true)
    fi
    echo "最新版 (オンライン確認):   ${latest_hint:-取得できませんでした}"
    local src fst boot root_dev
    src=$(findmnt -n -o SOURCE,FSTYPE /boot/efi 2>/dev/null || true)
    if [[ -n "$src" ]]; then
        fst=$(printf '%s' "$src" | awk '{print $2}')
        src=$(printf '%s' "$src" | awk '{print $1}')
        [[ "$fst" == "vfat" ]] && echo "    対象 EFI: $(plain_dev "$src")"
    fi
    boot=$(plain_dev "$(findmnt -n -o SOURCE /boot 2>/dev/null || true)")
    root_dev=$(plain_dev "$(findmnt -n -o SOURCE / 2>/dev/null || true)")
    if [[ -n "$boot" && "$boot" != "$root_dev" ]]; then
        echo "    対象 /boot: ${boot}"
    fi
    echo "    対象 ルート: ${root_dev}"
    local eff=""
    eff=$(bash -c '. "$1" >/dev/null 2>&1; printf %s "${GRUB_DEFAULT:-}"' _ "$GRUB_DEFAULT_FILE" 2>/dev/null || true)
    echo "GRUB_DEFAULT (実効値):     ${eff:-不明}"
    ls -l /usr/local/sbin/clonezilla-backup /usr/local/sbin/clonezilla-restore 2>/dev/null || \
        echo "ヘルパー:                  未設置 (setup で設置します)"
    echo "===================="
}

rename_iso_if_needed() {
    [[ -n "$ISO_FILE" ]] || die "${ISO_MOUNT}/clonezilla-live-*.iso が見つかりません。ISOファイルを ${ISO_MOUNT} に保存してください"
    case "$(basename "$ISO_FILE")" in
        clonezilla-live-*.iso) return 0 ;;
    esac
    local label newname dest
    label=$(blkid -p -o value -s LABEL "$ISO_FILE" 2>/dev/null || true)
    label=$(printf '%s' "$label" | sed 's/[^A-Za-z0-9._-]/-/g; s/--\+/-/g; s/^-//; s/-$//')
    [[ -n "$label" ]] || label="iso"
    newname="clonezilla-live-${label}.iso"
    dest="${ISO_MOUNT}/${newname}"
    [[ "$ISO_FILE" != "$dest" ]] || return 0
    if [[ -e "$dest" ]]; then
        die "改名先 ${dest} が既に存在します。手動で確認してください"
    fi
    echo "==> ISOファイルを改名します: ${ISO_FILE} -> ${dest}"
    mv "$ISO_FILE" "$dest"
    ISO_FILE="$dest"
    GRUB_ISO_PATH="/${newname}"
}

verify_iso() {
    local tmp
    tmp=$(mktemp -d)
    # shellcheck disable=SC2064
    trap "umount '${tmp}' >/dev/null 2>&1 || true; rmdir '${tmp}' >/dev/null 2>&1 || true" EXIT
    mount -o loop,ro "$ISO_FILE" "$tmp" || die "ISOをマウントして検証できませんでした: ${ISO_FILE}"
    local f
    for f in live/vmlinuz live/initrd.img live/filesystem.squashfs; do
        [[ -s "${tmp}/${f}" ]] || die "ISO内に ${f} が見つかりません (Clonezilla Live ISOではありません)"
    done
    umount "$tmp"
    rmdir "$tmp"
    trap - EXIT
    echo "==> ISO検証OK: ${ISO_FILE}"
}

ensure_grub_saved() {
    local eff=""
    eff=$(bash -c '. "$1" >/dev/null 2>&1; printf %s "${GRUB_DEFAULT:-}"' _ "$GRUB_DEFAULT_FILE" 2>/dev/null || true)
    [[ "$eff" == "saved" ]] && return 0
    mkdir -p "$GRUB_BACKUP_DIR"
    cp -a "$GRUB_DEFAULT_FILE" "${GRUB_BACKUP_DIR}/default-grub.bak.$(date +%Y%m%d-%H%M%S)"
    printf '\n# antix-isopart: grub-reboot 用\nGRUB_DEFAULT=saved\n' >> "$GRUB_DEFAULT_FILE"
    echo "注: GRUB_DEFAULT=saved を ${GRUB_DEFAULT_FILE} に追記しました"
}

add_manual_entry() {
    mkdir -p "$GRUB_BACKUP_DIR"
    cp -a "$GRUB_CUSTOM" "${GRUB_BACKUP_DIR}/40_custom.bak.$(date +%Y%m%d-%H%M%S)"
    if grep -q "${MANUAL_BEGIN}" "$GRUB_CUSTOM"; then
        sed -i "/${MANUAL_BEGIN}/,/${MANUAL_END}/d" "$GRUB_CUSTOM"
    fi
    {
        printf '\n'
        printf '%s\n' "$MANUAL_BEGIN"
        printf 'menuentry "%s" {\n' "$MANUAL_LABEL"
        printf '%s\n' \
            '    insmod part_gpt' \
            '    insmod lvm' \
            '    insmod ext2' \
            '    insmod loopback' \
            '    insmod iso9660'
        printf '    search --no-floppy --fs-uuid --set=isodev %s\n' "$ISO_PART_UUID"
        printf '    set isofile="%s"\n' "$GRUB_ISO_PATH"
        printf '%s\n' \
            '    loopback loop ($isodev)$isofile' \
            '    linux  (loop)/live/vmlinuz boot=live union=overlay username=user config components quiet noswap noeject nofastboot ip=frommedia locales=en_US.UTF-8 keyboard-layouts=NONE toram ocs_lang=en_US.UTF-8 findiso=$isofile' \
            '    initrd (loop)/live/initrd.img' \
            '}'
        printf '%s\n' "$MANUAL_END"
    } >> "$GRUB_CUSTOM"
}

# ---------- デスクトップショートカット ----------
list_desktop_users() {
    local users=()
    if [[ -n "${SUDO_USER:-}" ]] && getent passwd "$SUDO_USER" >/dev/null 2>&1; then
        users+=("$SUDO_USER")
    else
        local name
        while read -r name; do
            [[ -z "$name" || "$name" == "root" ]] && continue
            [[ -d "/home/$name" ]] || continue
            users+=("$name")
        done < <(getent passwd | awk -F: '$3>=1000 && $3<65534 {print $1}')
    fi
    printf '%s\n' "${users[@]:-}"
}

get_desktop_dir() {
    local user="$1" home desktop=""
    home=$(getent passwd "$user" | cut -d: -f6)
    if command -v xdg-user-dir >/dev/null 2>&1; then
        desktop=$(sudo -u "$user" xdg-user-dir DESKTOP 2>/dev/null || true)
    fi
    [[ -n "$desktop" ]] || desktop="$home/Desktop"
    printf '%s' "$desktop"
}

install_desktop_shortcuts() {
    local term=""
    local t
    for t in x-terminal-emulator roxterm gnome-terminal konsole xfce4-terminal xterm; do
        if command -v "$t" >/dev/null 2>&1; then
            term="$t"
            break
        fi
    done
    if [[ -z "$term" ]]; then
        echo "    WARN: ターミナルエミュレータが見つからないためショートカット作成をスキップ"
        return 0
    fi
    local term_exec_opt="-e"
    local term_real=""
    term_real=$(readlink -f "$(command -v "$term")" 2>/dev/null || true)
    [[ "${term_real##*/}" == "ptyxis" ]] && term_exec_opt="--"

    local user desktop
    while read -r user; do
        [[ -n "$user" ]] || continue
        desktop=$(get_desktop_dir "$user")
        if [[ ! -d "$desktop" ]]; then
            echo "    ${user} のデスクトップ (${desktop}) が存在しないためスキップ"
            continue
        fi
        cat > "${desktop}/バックアップ.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=バックアップ
Comment=Clonezilla 自動バックアップを実行
Exec=${term} ${term_exec_opt} sudo /usr/local/sbin/clonezilla-backup
Icon=drive-harddisk
Terminal=false
Categories=System;
EOF
        cat > "${desktop}/復元.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=復元
Comment=Clonezilla 自動リストアを実行
Exec=${term} ${term_exec_opt} sudo /usr/local/sbin/clonezilla-restore
Icon=view-refresh
Terminal=false
Categories=System;
EOF
        chmod 0755 "${desktop}/バックアップ.desktop" "${desktop}/復元.desktop"
        chown "${user}:" "${desktop}/バックアップ.desktop" "${desktop}/復元.desktop" 2>/dev/null || true
        if command -v gio >/dev/null 2>&1; then
            sudo -u "$user" gio set "${desktop}/バックアップ.desktop" metadata::trusted true 2>/dev/null || true
            sudo -u "$user" gio set "${desktop}/復元.desktop" metadata::trusted true 2>/dev/null || true
        fi
        echo "    ${user}: ${desktop} に「バックアップ」「復元」を作成"
    done < <(list_desktop_users)
}

remove_desktop_shortcuts() {
    local user desktop
    while read -r user; do
        [[ -n "$user" ]] || continue
        desktop=$(get_desktop_dir "$user")
        [[ -d "$desktop" ]] || continue
        rm -f "${desktop}/バックアップ.desktop" "${desktop}/復元.desktop"
        echo "    ${user} のデスクトップショートカットを削除 (${desktop})"
    done < <(list_desktop_users)
}

remove_entries() {
    # $1=begin marker $2=end marker
    if grep -q "$1" "$GRUB_CUSTOM" 2>/dev/null; then
        mkdir -p "$GRUB_BACKUP_DIR"
        cp -a "$GRUB_CUSTOM" "${GRUB_BACKUP_DIR}/40_custom.bak.$(date +%Y%m%d-%H%M%S)"
        sed -i "/$1/,/$2/d" "$GRUB_CUSTOM"
    fi
}

do_uninstall() {
    ((EUID == 0)) || die "root で実行してください (sudo ./setup-clonezilla-iso.sh --uninstall)"
    remove_entries "$MANUAL_BEGIN" "$MANUAL_END"
    remove_entries "# BEGIN antix-backup-auto" "# END antix-backup-auto"
    rm -f /usr/local/sbin/clonezilla-backup /usr/local/sbin/clonezilla-restore
    remove_desktop_shortcuts
    update-grub >/dev/null || die "update-grub に失敗しました"
    echo "アンインストール完了 (ISOファイル自体は残します)。"
}

main() {
    local action=""
    while (($#)); do
        case "$1" in
            --show) action="show" ;;
            --uninstall) action="uninstall" ;;
            --download-latest) DOWNLOAD_LATEST=1 ;;
            -h|--help) usage; exit 0 ;;
            *) die "不明な引数です: $1 (--show / --uninstall / --download-latest / 無指定のみ)" ;;
        esac
        shift
    done
    case "$action" in
        show) show_info; exit 0 ;;
        uninstall) do_uninstall; exit 0 ;;
    esac

    ((EUID == 0)) || die "root で実行してください (sudo ./setup-clonezilla-iso.sh)"
    [[ -f "${SCRIPT_DIR}/clonezilla-auto.sh" ]] || \
        die "clonezilla-auto.sh が見つかりません (setupスクリプトと同じフォルダに置いてください)"

    mountpoint -q "$ISO_MOUNT" || mount "$ISO_MOUNT" >/dev/null 2>&1 || \
        die "${ISO_MOUNT} がマウントされていません (先に /iso パーティションを用意してください)"
    detect_iso
    [[ -n "$ISO_PART_UUID" ]] || die "${ISO_MOUNT} のパーティションUUIDを取得できませんでした"

    echo "==> [1/5] Clonezilla ISO を検出・取得・検証"
    if ((DOWNLOAD_LATEST)) || [[ -z "$ISO_FILE" ]]; then
        # 最新版を /iso へダウンロードする (既に対象バージョンのファイルが
        # あればダウンロードはスキップされる)
        download_latest_iso
        detect_iso
    else
        rename_iso_if_needed
        detect_iso
    fi
    verify_iso

    echo "==> [2/5] ヘルパーを設置"
    install -m 0755 "${SCRIPT_DIR}/clonezilla-auto.sh" /usr/local/sbin/clonezilla-backup
    install -m 0755 "${SCRIPT_DIR}/clonezilla-auto.sh" /usr/local/sbin/clonezilla-restore

    echo "==> [3/5] GRUB手動エントリを追加"
    add_manual_entry

    echo "==> [4/5] デスクトップショートカットを作成"
    install_desktop_shortcuts

    echo "==> [5/5] GRUB_DEFAULT=saved を確認し update-grub を実行"
    ensure_grub_saved
    update-grub >/dev/null || die "update-grub に失敗しました"
    if [[ -f /boot/grub/grub.cfg ]] && ! grep -q "$MANUAL_LABEL" /boot/grub/grub.cfg; then
        die "手動エントリが grub.cfg に見つかりません"
    fi

    echo
    echo "セットアップ完了。"
    echo "  ISOファイル:          ${ISO_FILE}"
    echo "  手動起動:             GRUBメニュー「${MANUAL_LABEL}」"
    echo "  自動バックアップ実行: sudo clonezilla-backup"
    echo "  自動リストア実行:     sudo clonezilla-restore"
    echo "  検出結果の再確認:     sudo ./setup-clonezilla-iso.sh --show"
}

main "$@"
