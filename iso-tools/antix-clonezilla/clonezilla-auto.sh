#!/usr/bin/env bash
#
# clonezilla-auto.sh - Clonezilla Live ISO のループバックブートで
# 無人バックアップ / 無人リストアを実行する (antiX 向け)
#
# ubuntuui の「バックアップ/復元」(main.py 7.5節) の方式をシェル版に移植したもの:
#   - /iso 配下の clonezilla-live-*.iso を GRUB ループバックで起動する
#   - 実行ごとに /etc/grub.d/40_custom へ固定コマンド入りのエントリを生成し、
#     GRUB_DEFAULT=saved + grub-reboot で次回起動のみ Clonezilla を起動する
#   - toram により起動メディアのパーティションを読み書き可能にする
#   - 対象は EFI (/boot/efi) / /boot (別パーティション時) / ルート の順
#
# 配置方法 (setup-clonezilla-iso.sh が行う):
#   本ファイルを /usr/local/sbin/clonezilla-backup および
#   /usr/local/sbin/clonezilla-restore として同一内容で設置する。
#   実行時の名前 (basename) でバックアップ/リストアを切り替える。
#   もしくは引数 backup / restore でも起動できる。
#
# 使い方:
#   sudo clonezilla-backup    # 保存先パーティション選択 (既定: /iso) -> 再起動で自動バックアップ
#   sudo clonezilla-restore   # 元パーティション/イメージ選択 -> yes確認 -> 再起動で自動リストア
#
set -euo pipefail
export LC_ALL=C

ISO_MOUNT="${ISO_MOUNT:-/iso}"
IMAGE_PREFIX="${IMAGE_PREFIX:-antix}"
# 旧 ubuntu-UI 時代のイメージ名。生成には使わないが、復元一覧・復元対象には残す
LEGACY_IMAGE_PREFIX="${LEGACY_IMAGE_PREFIX:-ubuntu}"
GRUB_CUSTOM="/etc/grub.d/40_custom"
GRUB_DEFAULT_FILE="/etc/default/grub"
GRUB_BACKUP_DIR="/root/grub-backups"
ENTRY_BEGIN="# BEGIN antix-backup-auto"
ENTRY_END="# END antix-backup-auto"
BACKUP_LABEL="Clonezilla Auto Backup (antix)"
RESTORE_LABEL="Clonezilla Auto Restore (antix)"

die() { echo "エラー: $*" >&2; exit 1; }
plain_dev() { printf '%s' "$1" | sed 's/\[[^]]*\]$//'; }

TMPMNT=""
cleanup_tmp() {
    if [[ -n "${TMPMNT}" && -d "${TMPMNT}" ]]; then
        umount "${TMPMNT}" >/dev/null 2>&1 || true
        rmdir "${TMPMNT}" >/dev/null 2>&1 || true
    fi
}
trap cleanup_tmp EXIT

# ---------- パーティション一覧 (TYPE=part, swap除外) ----------
declare -a PART_NAMES=() PART_SIZES=() PART_FSTYPES=() PART_MNTS=()
load_partitions() {
    local line name size fs mnt
    PART_NAMES=(); PART_SIZES=(); PART_FSTYPES=(); PART_MNTS=()
    while IFS= read -r line; do
        name=$(printf '%s' "$line" | sed -n 's/.*NAME="\([^"]*\)".*/\1/p')
        size=$(printf '%s' "$line" | sed -n 's/.*SIZE="\([^"]*\)".*/\1/p')
        fs=$(printf '%s' "$line" | sed -n 's/.*FSTYPE="\([^"]*\)".*/\1/p')
        mnt=$(printf '%s' "$line" | sed -n 's/.*MOUNTPOINT="\([^"]*\)".*/\1/p')
        [[ -n "$name" ]] || continue
        PART_NAMES+=("$name"); PART_SIZES+=("$size"); PART_FSTYPES+=("$fs"); PART_MNTS+=("$mnt")
    done < <(lsblk -P -o NAME,SIZE,FSTYPE,MOUNTPOINT,TYPE 2>/dev/null | grep 'TYPE="part"' | grep -v 'FSTYPE="swap"' || true)
    ((${#PART_NAMES[@]} > 0)) || die "パーティションが見つかりません"
}

SELECTED_DEV=""
select_partition() {
    # $1=見出し $2=既定デバイス (空ならなし)
    local title="$1" default_dev="$2" i sel default_idx=0
    echo "==> ${title}:"
    for ((i = 0; i < ${#PART_NAMES[@]}; i++)); do
        local mark=""
        if [[ -n "$default_dev" && "/dev/${PART_NAMES[$i]}" == "$default_dev" ]]; then
            mark=" (*)"; default_idx=$((i + 1))
        fi
        printf '%2d) %-12s %10s  fs=%-8s mount=%s%s\n' \
            $((i + 1)) "/dev/${PART_NAMES[$i]}" "${PART_SIZES[$i]}" \
            "${PART_FSTYPES[$i]:-(none)}" "${PART_MNTS[$i]:-(none)}" "$mark"
    done
    while :; do
        if ((default_idx > 0)); then
            read -rp "番号を選択 (1-${#PART_NAMES[@]}, Enter=${default_idx}): " sel
            [[ -z "$sel" ]] && sel=$default_idx
        else
            read -rp "番号を選択 (1-${#PART_NAMES[@]}): " sel
        fi
        if [[ "$sel" =~ ^[0-9]+$ ]] && ((sel >= 1 && sel <= ${#PART_NAMES[@]})); then
            break
        fi
        echo "無効な番号です。もう一度入力してください。"
    done
    SELECTED_DEV="/dev/${PART_NAMES[$((sel - 1))]}"
}

# ---------- バックアップ/リストア対象 (EFI, /boot, ルート の順) ----------
declare -a TARGETS=()
compute_targets() {
    TARGETS=()
    local src fst boot root_dev
    src=$(findmnt -n -o SOURCE,FSTYPE /boot/efi 2>/dev/null || true)
    if [[ -n "$src" ]]; then
        fst=$(printf '%s' "$src" | awk '{print $2}')
        src=$(printf '%s' "$src" | awk '{print $1}')
        [[ "$fst" == "vfat" ]] && TARGETS+=("$(plain_dev "$src")")
    fi
    boot=$(findmnt -n -o SOURCE /boot 2>/dev/null || true)
    root_dev=$(plain_dev "$(findmnt -n -o SOURCE / 2>/dev/null || true)")
    if [[ -n "$boot" ]]; then
        boot=$(plain_dev "$boot")
        [[ "$boot" != "$root_dev" ]] && TARGETS+=("$boot")
    fi
    [[ -n "$root_dev" ]] && TARGETS+=("$root_dev")
    ((${#TARGETS[@]} > 0)) || die "バックアップ対象パーティション (/ 等) を検出できませんでした"
}

# ---------- Clonezilla ISO の検出 ----------
ISO_FILE="" ISO_PART_DEV="" ISO_PART_UUID="" GRUB_ISO_PATH=""
find_iso() {
    mountpoint -q "$ISO_MOUNT" || mount "$ISO_MOUNT" >/dev/null 2>&1 || \
        die "${ISO_MOUNT} がマウントされていません (先に setup-clonezilla-iso.sh を実行してください)"
    ISO_PART_DEV=$(plain_dev "$(findmnt -n -o SOURCE --target "$ISO_MOUNT" | head -1)")
    [[ -n "$ISO_PART_DEV" ]] || die "${ISO_MOUNT} のデバイスを特定できませんでした"
    ISO_PART_UUID=$(blkid -s UUID -o value "$ISO_PART_DEV" 2>/dev/null || true)
    [[ -n "$ISO_PART_UUID" ]] || die "${ISO_PART_DEV} のUUIDを取得できませんでした"

    # 複数ある場合は更新日時が最新のものを採用する
    ISO_FILE=$(find "$ISO_MOUNT" -maxdepth 1 -type f -name 'clonezilla-live-*.iso' \
        -printf '%T@\t%p\n' 2>/dev/null | sort -n | tail -n 1 | cut -f2-)
    [[ -n "$ISO_FILE" ]] || die "${ISO_MOUNT} に clonezilla-live-*.iso が見つかりません (setup-clonezilla-iso.sh を実行してください)"

    local iso_mnt
    iso_mnt=$(findmnt -n -o TARGET --source "$ISO_PART_DEV" | head -1)
    iso_mnt=${iso_mnt:-/}
    case "$ISO_FILE" in
        "$iso_mnt"/*) GRUB_ISO_PATH="/${ISO_FILE#"$iso_mnt"/}" ;;
        *) die "${ISO_FILE} はマウントポイント ${iso_mnt} 配下にありません" ;;
    esac
}

# ---------- イメージ一覧 (dev をマウントして prefix-* ディレクトリ) ----------
declare -a IMAGES=()
IMG_MNT=""
list_images() {
    # $1=device。IMG_MNT にマウント先 (既存マウント or 一時roマウント) を返す
    local dev="$1"
    [[ -b "$dev" ]] || die "${dev} はブロックデバイスではありません"
    IMG_MNT=$(findmnt -n -o TARGET --source "$dev" 2>/dev/null | head -1 || true)
    if [[ -z "$IMG_MNT" ]]; then
        TMPMNT=$(mktemp -d)
        mount -o ro "$dev" "$TMPMNT" || die "${dev} をマウントできませんでした"
        IMG_MNT="$TMPMNT"
    fi
    IMAGES=()
    # 生成用 (antix-*) に加え、旧形式 (ubuntu-*) も復元できるよう一覧に含める
    local -a prefixes=("$IMAGE_PREFIX")
    if [[ "$LEGACY_IMAGE_PREFIX" != "$IMAGE_PREFIX" ]]; then
        prefixes+=("$LEGACY_IMAGE_PREFIX")
    fi
    local pfx d
    for pfx in "${prefixes[@]}"; do
        for d in "$IMG_MNT"/${pfx}-*; do
            [[ -d "$d" ]] || continue
            IMAGES+=("$(basename "$d")")
        done
    done
}

# ---------- GRUB_DEFAULT=saved の保証 ----------
ensure_grub_saved() {
    local eff=""
    eff=$(bash -c '. "$1" >/dev/null 2>&1; printf %s "${GRUB_DEFAULT:-}"' _ "$GRUB_DEFAULT_FILE" 2>/dev/null || true)
    if [[ "$eff" == "saved" ]]; then
        return 0
    fi
    mkdir -p "$GRUB_BACKUP_DIR"
    cp -a "$GRUB_DEFAULT_FILE" "${GRUB_BACKUP_DIR}/default-grub.bak.$(date +%Y%m%d-%H%M%S)"
    # 末尾に追記して確実に saved にする (antiX の条件付き上書きにも勝つ)
    printf '\n# antix-isopart: grub-reboot 用\nGRUB_DEFAULT=saved\n' >> "$GRUB_DEFAULT_FILE"
    echo "注: GRUB_DEFAULT=saved を ${GRUB_DEFAULT_FILE} に追記しました（1回限りのブート選択に必要）"
}

# ---------- GRUB エントリ生成 ----------
build_entry() {
    # $1=label $2=ocs_run $3=prerun_dev
    local label="$1" ocs_run="$2" prerun_dev="$3"
    local params="boot=live union=overlay username=user config components quiet noswap noeject nofastboot ip=frommedia locales=en_US.UTF-8 keyboard-layouts=NONE toram ocs_lang=en_US.UTF-8 ocs_live_batch=\"yes\" ocs_final_action=reboot"
    {
        printf '\n'
        printf '%s\n' "$ENTRY_BEGIN"
        printf 'menuentry "%s" {\n' "$label"
        printf '%s\n' \
            '    insmod part_gpt' \
            '    insmod lvm' \
            '    insmod ext2' \
            '    insmod loopback' \
            '    insmod iso9660'
        printf '    search --no-floppy --fs-uuid --set=isodev %s\n' "$ISO_PART_UUID"
        printf '    set isofile="%s"\n' "$GRUB_ISO_PATH"
        printf '%s\n' '    loopback loop ($isodev)$isofile'
        printf '    linux  (loop)/live/vmlinuz %s ocs_prerun="mount %s /home/partimag" ocs_live_run="%s" findiso=$isofile\n' \
            "$params" "$prerun_dev" "$ocs_run"
        printf '%s\n' '    initrd (loop)/live/initrd.img' '}'
        printf '%s\n' "$ENTRY_END"
    }
}

write_entry_block() {
    # $1=label $2=ocs_run $3=prerun_dev
    mkdir -p "$GRUB_BACKUP_DIR"
    cp -a "$GRUB_CUSTOM" "${GRUB_BACKUP_DIR}/40_custom.bak.$(date +%Y%m%d-%H%M%S)"
    if grep -q "${ENTRY_BEGIN}" "$GRUB_CUSTOM"; then
        sed -i "/${ENTRY_BEGIN}/,/${ENTRY_END}/d" "$GRUB_CUSTOM"
    fi
    build_entry "$1" "$2" "$3" >> "$GRUB_CUSTOM"
}

arm_and_update() {
    # $1=label
    ensure_grub_saved
    echo "==> update-grub を実行中..."
    update-grub >/dev/null || die "update-grub に失敗しました"
    local cfg=""
    for cfg in /boot/grub/grub.cfg; do
        if [[ -f "$cfg" ]] && grep -q "$1" "$cfg"; then
            break
        fi
        cfg=""
    done
    [[ -n "$cfg" ]] || die "生成したエントリが grub.cfg に見つかりません"
    grub-reboot "$1" || die "grub-reboot に失敗しました"
}

free_space_warn() {
    # $1=dest_dev $2=dest_mnt
    local avail used=0 t m u
    avail=$(df -B1 --output=avail "$2" 2>/dev/null | tail -1 || true)
    for t in "${TARGETS[@]}"; do
        m=$(findmnt -n -o TARGET --source "$t" 2>/dev/null | head -1 || true)
        [[ -n "$m" ]] || continue
        u=$(df -B1 --output=used "$m" 2>/dev/null | tail -1 || true)
        [[ "$u" =~ ^[0-9]+$ ]] && used=$((used + u))
    done
    echo "    保存先空き: $((avail / 1024 / 1024))MiB / 対象使用量合計: $((used / 1024 / 1024))MiB (圧縮されるためこの限りではありません)"
    if [[ "$avail" =~ ^[0-9]+$ ]] && ((avail < 1024 * 1024 * 1024)); then
        die "保存先の空きが1GiB未満です"
    fi
}

# ---------- バックアップ ----------
do_backup() {
    ((EUID == 0)) || die "root で実行してください (sudo clonezilla-backup)"
    find_iso
    compute_targets
    load_partitions
    select_partition "バックアップイメージの保存先パーティションを選択してください" "$ISO_PART_DEV"
    local dest="$SELECTED_DEV"

    list_images "$dest"
    local img_name="${IMAGE_PREFIX}-$(date +%F)"
    local exists=0 im
    for im in "${IMAGES[@]}"; do [[ "$im" == "$img_name" ]] && exists=1; done
    if ((exists)); then
        img_name="${IMAGE_PREFIX}-$(date +%Y-%m-%d-%H%M%S)"
    fi

    echo
    echo "===== バックアップ内容 ====="
    echo "保存先パーティション: ${dest} (${IMG_MNT})"
    echo "イメージ名:           ${img_name}"
    echo "対象パーティション:   ${TARGETS[*]}"
    free_space_warn "$dest" "$IMG_MNT"
    echo "============================"

    local ocs_run="ocs-sr -q2 -j2 -z1p -sc -p reboot -batch saveparts ${img_name} ${TARGETS[*]}"
    write_entry_block "$BACKUP_LABEL" "$ocs_run" "$dest"
    cleanup_tmp
    arm_and_update "$BACKUP_LABEL"

    echo "準備完了: 次回起動で「${BACKUP_LABEL}」が起動し、自動バックアップが実行されます。"
    local ans=""
    read -rp "このまま再起動してバックアップを開始しますか? [y/N]: " ans || true
    case "${ans,,}" in
        y|yes)
            echo "再起動します..."
            sync
            reboot
            ;;
        *)
            echo "再起動しませんでした。次回の再起動時に自動バックアップが実行されます。"
            echo "中止したい場合は再起動前に grub-reboot を解除してください (grubenv の next_entry を削除)。"
            ;;
    esac
}

# ---------- リストア ----------
do_restore() {
    ((EUID == 0)) || die "root で実行してください (sudo clonezilla-restore)"
    find_iso
    compute_targets
    load_partitions
    select_partition "バックアップイメージが入っているパーティションを選択してください" "$ISO_PART_DEV"
    local src="$SELECTED_DEV"

    list_images "$src"
    ((${#IMAGES[@]} > 0)) || die "${src} に ${IMAGE_PREFIX}-* / ${LEGACY_IMAGE_PREFIX}-* のバックアップイメージが見つかりません"

    echo "==> リストアするバックアップイメージを選択してください:"
    local i sel
    for ((i = 0; i < ${#IMAGES[@]}; i++)); do
        printf '%2d) %s\n' $((i + 1)) "${IMAGES[$i]}"
    done
    while :; do
        read -rp "番号を選択 (1-${#IMAGES[@]}): " sel
        if [[ "$sel" =~ ^[0-9]+$ ]] && ((sel >= 1 && sel <= ${#IMAGES[@]})); then
            break
        fi
        echo "無効な番号です。もう一度入力してください。"
    done
    local img="${IMAGES[$((sel - 1))]}"
    [[ "$img" =~ ^(${IMAGE_PREFIX}|${LEGACY_IMAGE_PREFIX})-[A-Za-z0-9._-]+$ ]] || die "不正なイメージ名です: ${img}"

    echo
    echo "===== リストア内容 (対象パーティションは上書きされます) ====="
    echo "リストア元パーティション: ${src}"
    echo "バックアップイメージ:     ${img}"
    echo "リストア先:               ${TARGETS[*]}"
    echo "=============================================================="
    local ans=""
    read -rp "この内容でリストアを開始しますか? (yes で開始、それ以外は中止): " ans || true
    if [[ "$ans" != "yes" ]]; then
        echo "中止しました。再起動は行いません。"
        exit 1
    fi

    local ocs_run="ocs-sr -g auto -k -scr -p reboot -batch restoreparts ${img} ${TARGETS[*]}"
    write_entry_block "$RESTORE_LABEL" "$ocs_run" "$src"
    cleanup_tmp
    arm_and_update "$RESTORE_LABEL"

    echo "リストア元: ${src} / イメージ: ${img}"
    echo "再起動してリストアを開始します..."
    sync
    reboot
}

main() {
    local mode=""
    case "$(basename "$0")" in
        *backup*) mode="backup" ;;
        *restore*) mode="restore" ;;
    esac
    if [[ -z "$mode" ]]; then
        mode="${1:-}"
        case "$mode" in
            backup|restore) ;;
            *) echo "使い方: sudo $(basename "$0") [backup|restore]" >&2; exit 2 ;;
        esac
    fi
    case "$mode" in
        backup) do_backup ;;
        restore) do_restore ;;
    esac
}

main "$@"
