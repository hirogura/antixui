# antix-clonezilla

antiX で Clonezilla Live ISO を使ったパーティション単位の無人バックアップ/リストアを
行うためのスクリプトです。

`/iso` パーティションに保存した Clonezilla Live ISO を GRUB ループバックブートで
起動し（ubuntuui の「バックアップ/復元」と同方式）、自動でバックアップまたは
リストアを実行して通常の antiX へ戻ります。デスクトップの「バックアップ」
「復元」ショートカットからも実行できます。

## 最初に：GitHubからファイルを取得する

```sh
# git が無い環境では先にインストールする (Debian/antiX の場合)
sudo apt update && sudo apt install -y git

git clone https://github.com/hirogura/antix-clonezilla.git
cd antix-clonezilla
ls -l clonezilla-auto.sh setup-clonezilla-iso.sh README.md
chmod +x setup-clonezilla-iso.sh clonezilla-auto.sh
```

- 以後の手順は、この取得したフォルダ（`antix-clonezilla`）の中で実行します。
- git を使わない場合は、GitHub ページの **Code → Download ZIP** でも取得できます。
  その場合は展開したフォルダへ移動し、各スクリプトに実行権限を付けてください。

## 前提

- `/iso` パーティションが作成・マウント済みであること
  （パーティションの作成は [antix-resize](https://github.com/hirogura/antix-resize)
  リポジトリの手順で行えます）
- GRUB2（EFI / BIOS どちらでも可）
- 十分な空き容量（ISOファイル約600MB＋バックアップイメージ分）
- `toram` でClonezilla本体をRAMへ展開するため、数GiB以上のRAMを推奨

確認コマンド:

```sh
findmnt -n -o SOURCE,FSTYPE /iso
lsblk -o NAME,SIZE,TYPE,PTTYPE,FSTYPE,MOUNTPOINTS
```

## セットアップ

```sh
cd antix-clonezilla
sudo ./setup-clonezilla-iso.sh --show            # 検出結果を確認（変更しない）
sudo ./setup-clonezilla-iso.sh                   # セットアップを実行
sudo ./setup-clonezilla-iso.sh --download-latest # 最新版ISOを取得して使う場合
```

セットアップでは以下を行います。

1. `/iso` 配下の Clonezilla Live ISO を検出する
   （見つからなければSourceForgeから**最新版を `/iso` へダウンロード**します。
   `--download-latest` を付けた場合は、既存ISOがあっても最新版を取得します。
   バージョンを指定する場合は `CLONEZILLA_VERSION=3.3.5-7` のように環境変数で指定できます）
2. ISOを読み取り専用で検証する（`live/vmlinuz` 等の存在確認）
3. ヘルパー `clonezilla-backup` / `clonezilla-restore` を
   `/usr/local/sbin/` へ設置する
4. GRUBメニューへ手動起動用エントリ「Clonezilla Live (iso loopback)」を追加する
5. デスクトップに「バックアップ」「復元」ショートカットを作成する
   （クリックするとターミナルが開いて各ヘルパーが実行されます）
6. `update-grub` を実行する

## 使い方

### バックアップ

```sh
sudo clonezilla-backup
# またはデスクトップの「バックアップ」をクリック
```

- 保存先パーティションを選択します（既定は `/iso` パーティション）
- イメージ名は `antix-YYYY-MM-DD`（同名がある場合は日時付きになります）
- 対象は EFI / `/boot`（別パーティション時）/ ルートパーティションです
- 再起動を聞かれるので再起動すると、Clonezilla Live が自動でバックアップして
  再起動し、通常のantiXに戻ります

### リストア（復元）

```sh
sudo clonezilla-restore
# またはデスクトップの「復元」をクリック
```

- リストア元のパーティションとバックアップイメージを選択し、`yes` と入力して
  確定すると、再起動して自動でリストアします
- **対象パーティション（EFI/boot/ルート）はバックアップ内容で上書きされます**
- 実行前に対象とイメージを必ず確認してください

### 手動起動

GRUBメニューから「Clonezilla Live (iso loopback)」を選ぶと、Clonezilla Live の
対話メニューで起動します。

## 結果の確認

```sh
ls -lh /iso                  # antix-YYYY-MM-DD イメージができている
lsblk -f
df -h / /iso
```

バックアップイメージのフォルダには、パーティション情報やClonezillaのログ情報
（`Info-OS-prober.txt`、`blkdev.json` 等）が保存されています。

## 仕組み

- GRUBエントリは実行ごとに `/etc/grub.d/40_custom` へ動的に生成されます
  （旧エントリは置き換えられ、変更前の `40_custom` は `/root/grub-backups/` に保存）
- `GRUB_DEFAULT=saved` と `grub-reboot` により、次回起動のみClonezillaが起動します
- 起動はISOファイルのループバックで、`toram` によりClonezilla本体をRAMへ展開します
  （起動元の `/iso` パーティションを読み書き可能にマウントできるようにするため）
- バックアップ/リストアは `ocs-sr` をバッチモードで実行します
  - バックアップ: `ocs-sr -q2 -j2 -z1p -sc -p reboot -batch saveparts <イメージ> <対象>`
  - リストア: `ocs-sr -g auto -k -scr -p reboot -batch restoreparts <イメージ> <対象>`

## アンインストール

```sh
sudo ./setup-clonezilla-iso.sh --uninstall
```

GRUBエントリ、ヘルパー、デスクトップショートカットを削除し、
`update-grub` を再実行します（ISOファイルとバックアップイメージは残します）。

## 制限事項

- Secure Boot が有効な環境では、署名されていないカーネルのループバックブートが
  できない場合があります
- バックアップイメージの保存先には十分な空き容量が必要です
  （圧縮されるため、対象の使用量より少ない空きでも可能な場合があります）
- リストアは対象パーティションを上書きします。実行は慎重に
