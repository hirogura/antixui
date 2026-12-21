# antix-isopart バンドル（別環境で実施する手順）

antiX（ext4ルート）のパーティションを縮小し、ディスク後半に ISO 保存用
（ext4、ラベル `iso`、マウント先 `/iso`）パーティションを作成する一式です。
起動中のターミナルで容量を予約し、**次回起動時（initramfs、ルート未マウント時）**に
ext4 の縮小とパーティション作成を自動実行します。

## 最初に：GitHubからファイルを取得する

別環境では、まずこのリポジトリから必要なファイル一式を取得します。

```sh
# git が無い環境では先にインストールする (Debian/antiX の場合)
sudo apt update && sudo apt install -y git

git clone https://github.com/hirogura/antix-resize.git
cd antix-resize
ls -l reserve.sh initramfs-hook initramfs-local-premount README.md
chmod +x reserve.sh
```

- 以後の手順は、この取得したフォルダ（`antix-resize`）の中で実行します。
- `reserve.sh` 単体では動きません。`initramfs-hook` / `initramfs-local-premount` を
  含めた一式が必要です。
- git を使わない場合は、GitHub ページの **Code → Download ZIP** でも取得できます。
  その場合は展開したフォルダへ移動し、`reserve.sh` に実行権限を付けてください
  （`chmod +x reserve.sh`）。

## ファイル

| ファイル | 役割 |
|---|---|
| `reserve.sh` | 起動中に実行。容量計算、hook/premount の設置、initramfs 再構築、作業指示 `job` の記録 |
| `initramfs-hook` | initramfs に `resize2fs` / `sfdisk` / 本物 `mke2fs` 等を同梱する |
| `initramfs-local-premount` | 次回起動時に実際に縮小・作成・フォーマットを行う |
| `README.md` | この手順書 |

## 前提条件（対象環境）

次をすべて満たす環境でのみ実行できます（満たさない場合は `reserve.sh` が安全に停止します）。

- Debian系（antiX等）で **initramfs-tools** を使用している
- ルートファイルシステムが **ext4**
- ディスクが **GPT** または **MBR (dos)** で、ルートパーティションが**ディスク最後尾のパーティション**
  - 起動方式（UEFI / BIOS）自体は問いません。判定はパーティションテーブル形式で行います
  - BIOS（legacy）起動の典型である MBR 環境でも実行できます（GPT と同じ手順で縮小・作成します）
  - MBR の場合は、ルートが**基本パーティション（1〜4）**で、基本パーティションの
    **空きスロット（1〜4の未使用番号）が1つ以上**あることが必要です
    （論理パーティションのルート／拡張パーティション内への作成は未対応です）
- LUKS / LVM / Btrfs / XFS ルートではない
- 十分な空き容量（縮小後も FS最小サイズ＋2GiB以上の余裕が必要）

確認コマンド:

```sh
lsblk -o NAME,SIZE,TYPE,PTTYPE,FSTYPE,MOUNTPOINTS
findmnt -n -o SOURCE,FSTYPE /
```

## 手順

### 0. 準備

- 対象ディスクのバックアップを取得する（必須）
- ノートPC等は電源に接続する
- 上記「最初に」で GitHub から取得したフォルダ（`antix-resize`）で作業する

### 1. 計画を確認する（何も変更しない）

```sh
cd antix-resize
sudo ./reserve.sh --dry-run 10G
```

表示される「縮小後」サイズと ISO パーティション位置を確認します。
（`10G` の部分を希望サイズに変えます。例: `20G`、`512M`。2GiB以上）

### 2. 予約する

```sh
sudo ./reserve.sh 10G
```

対話プロンプトで `yes` と入力します（スクリプト実行時は `--yes` を付けて省略可能）。
この時点ではまだパーティションは縮小されません。行われるのは以下です。

- `sfdisk -d` の出力を `/root/antix-isopart/partition-table.<日時>.txt` に保存
- `/etc/initramfs-tools/hooks/antix-isopart` と
  `/etc/initramfs-tools/scripts/local-premount/antix-isopart` を設置
- `update-initramfs -u -k all` で全カーネル分の initramfs を再構築し、
  `lsinitramfs` で同梱ツール（`resize2fs` / `sfdisk` / `antix-mke2fs`）を検証
- `/etc/antix-isopart/job` に作業指示を記録

swapファイル（例: `/swap/swap`）がある場合は原則そのまま。
大きく縮めたい場合のみ `--drop-swapfile` を付けてください（fstabを修正します）。

### 3. 再起動する

```sh
sudo reboot
```

再起動中、initramfs が次を自動実行します。

1. ルートを一時マウントして `job` と UUID を検証
2. アンマウント → `e2fsck` → `resize2fs` で FS を縮小 → `e2fsck`
3. `sfdisk -N` でパーティションを縮小（開始位置・UUIDは不変）
4. `sfdisk --append` で後半にパーティションを作成
5. 本物の `mke2fs` で ext4（ラベル `iso`）にフォーマット
6. `/etc/fstab` へ `/iso` を登録し、`job` を削除して通常起動

**途中で電源を切らないでください。** 途中で中断しても現在の状態から
次回起動時に続きが再開されます。

### 4. 結果を確認する

```sh
lsblk -f                 # vda2 が縮小され、後半に ext4 ラベル iso ができている
df -h / /iso             # /iso がマウントされている
findmnt /iso
grep iso /etc/fstab
cat /var/log/antix-isopart.log
ls /etc/antix-isopart/   # job が消えていること
```

`/iso` は root 所有のため、ISOファイルの配置は `sudo cp` 等で行います。

## 関連：Clonezillaバックアップ/復元

このリポジトリは `/iso` パーティションの作成（リサイズ）までを担当します。
作成した `/iso` を使った Clonezilla Live ISO のループバックブートによる
自動バックアップ/リストアは、専用リポジトリ
[antix-clonezilla](https://github.com/hirogura/antix-clonezilla) の手順で行えます。

## 中止・失敗時

- 再起動前に中止: `sudo ./reserve.sh --cancel`
- 縮小前の検証に失敗した場合はパーティションを一切変更せず、
  `/etc/antix-isopart/job.failed` に退避され、通常起動します。
  理由は `/var/log/antix-isopart.log` に記録されます。
- 縮小開始後に失敗した場合は `job` が残り、次回起動時に続きから再開されます。

## 戻し方（完了後）

1. `/iso` をアンマウントし、`/etc/fstab` の該当行を削除
2. initramfs 上（または Live USB から）`resize2fs` で FS を元のサイズに戻してから、
   `sfdisk` でパーティションを元に戻す（FS より先にパーティションを小さくしないこと）。
   バックアップした `partition-table.<日時>.txt` を使えます
3. swapファイルを削除していた場合は再作成してください

## 制限事項

- 対応するのは「初回の作成のみ」です。作成後はルートの後ろに iso パーティションが
  あるため、追加の縮小には未対応です（iso パーティションの移動・再作成が必要）。
- MBR (BIOS) 環境では、ルートの開始位置は変えず、MBR〜先頭パーティション間の領域
  （GRUB の `core.img` 等）にも触れないため、ブートローダはそのまま使えます。
  ただし論理パーティションのルート、および基本パーティション 1〜4 が埋まった
  ディスクには対応していません。
- カーネルを複数併用する環境では全 initrd が再構築されます。
- initramfs 内の `mke2fs` は BusyBox アプレットの場合があるため、本物のバイナリを
  `antix-mke2fs` として同梱する方式にしています（hook 側で BusyBox リンクを除去）。
