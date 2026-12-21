# antiX-UI

Webベースのサーバー管理ツール **antiX Linux専用版** (現在のバージョン: **v.6.8.5**)。Tailscale内のHTTPS経由でアクセス可能です。

ubuntu-UI (https://github.com/hirogura/ubuntuui) の後継系譜 (serv-UI → ubuntu-UI → antiX-UI) で、antiX Linux 26 (Debian trixie + 初期化システム runit) 向けに移植したものです。

- サービス管理は systemd ではなく **runit** (`/etc/sv` 定義 + `/etc/service` リンク) を直接扱います (旧 antixui の systemctl shim は廃止)
- Wi-Fi 管理は NetworkManager ではなく **ConnMan** (`connmanctl` + D-Bus エージェント) を使います
- 蓋閉じ設定は systemd-logind ではなく **acpid** (`/etc/acpi/lid-action.sh` + `/etc/default/acpi-support` の `LID_ACTION`) を使います (systemd 環境では logind の `HandleLidSwitch`)
- リモート操作は **noVNC (x11vnc)** 方式です。このPCの実画面 (デスクトップ :0) を x11vnc が localhost:5900 で配信し、websockify/noVNC (127.0.0.1:6081) が Tailscale Serve (HTTPS:6081) 経由でテールネット内のみ公開します (VM Manager の websockify は 127.0.0.1:6080 で token 必須のためポートを共用しません。旧 SelfRDP/IronRDP と xrdp 管理は廃止)
- 連携アプリ (selfcode / Easy LXD / VM Manager / Disk Manager / selfEx / Ventoy-UI) のソースは **すべてこのリポジトリに同梱**し、GitHub から取得しません (ubuntu-UI v4 と同じ方式)。各アプリは antiX-UI の `/<app>/` プロキシ経由で右ペインに埋め込み表示するため、別の公開ポートは不要です
- 記事 [antiX Linux 26をインストール（2026年12月版）](https://hirogura.com/post/75470) の初期設定手順 (日本語入力、antiXアップデータ後の日本語入力修復、Bing壁紙、Chrome、NumLock など) を「アプリ/設定」ページから実行できます

## 機能

| 機能 | 説明 |
|------|------|
| ダッシュボード | CPU使用率・温度・メモリ・ディスク使用率・ネットワーク通信量・システム情報（ホスト名/OS/カーネル/稼働時間など）・トッププロセスを表示 |
| サービス管理 | runitサービス (`/etc/service`, `/etc/sv`) と sysvinit スクリプトの一覧表示、起動・停止・再起動・有効/無効化・ステータス確認 |
| パッケージ管理 | aptアップデート確認・一括更新・個別更新・依存関係の修復・apt/dpkgロック解除・強制一括更新・不要パッケージ削除。antiX標準の GUI アップデータ (yad-updater、dist-upgrade) を「アップデート ターミナル」(apt upgrade) とは別ボタンで実行可能 |
| 公開ポート | TCP/UDPでリッスン中のサービス検出と LAN 到達性表示 (UFW / Tailscale 反映) |
| ターミナル | ブラウザ上のWebターミナル（ユーザーアカウントで `~` に接続）。セッション保持でブラウザを閉じても処理継続 |
| Wi-Fi管理 | ConnMan 経由で周囲のWi-Fiスキャン・接続（パスワード入力・D-Busエージェント）・切断・保存設定の削除・Wi-Fi機能の有効/無効切替 |
| ディスク情報 | パーティション・マウント・ファイルシステム・使用率の情報表示専用ページ（操作は Disk Manager で実施） |
| Disk Manager | 同梱ソースからオンデマンド導入。パーティションのマウント（一時/永続）・作成・拡張・削除、LVM (VG/LV) の作成・リサイズ・削除。`/diskmanager/` プロキシ経由で埋め込み表示 |
| GRUB編集 | GRUBエントリーの一覧・削除、ISOループブートエントリーの追加、antiX ISOダウンロード (SourceForge から選択して `/iso` へダウンロード、進捗・キャンセル対応)、次回起動時のみGRUBメニューを表示 (復元は runit の rc-local.d フックを使用)、GRUBメニューの表示時間 (GRUB_TIMEOUT) の変更。ISOは `/iso` 内を検索します。「/iso 状態」カードでは /iso パーティションと ISO ファイルの状態を表示し、同梱の antix-resize でパーティション作成の計画確認/作成予約を行えます。Clonezilla のセットアップ関連 (検出表示/セットアップ/最新版ISO取得/解除) は「バックアップ/復元」タブの Clonezilla セットアップカードにまとめています |
| 連携アプリ (selfEx / selfcode / Easy LXD / VM Manager) | 同梱ソースからオンデマンド導入。未インストールなら確認ダイアログ後にターミナルでインストール。導入後は右ペインの専用ページにプロキシ経由で埋め込み表示（別ポート不要） |
| リモート操作 | noVNC (x11vnc) でこのPCの実画面 (デスクトップ :0) をブラウザタブ内に埋め込み表示・操作可能。セットアップボタンからパッケージ導入・runitサービス登録・Tailscale Serve (HTTPS:6081) 公開まで自動で行います (旧 SelfRDP/IronRDP と xrdp 管理は廃止)。「半角/全角」ボタンで noVNC へ `XK_Zenkaku_Hankaku` (0xff2a) の keysym を postMessage で渡し、接続先の IME を切り替えます (iframe は :6081 の別オリジンのため、受け側は同一ホストの親フレームからの送信も受け付ける。旧受け側が入っている導入環境では、「リモート操作」ページを開いた時点で受け側が自動移行されます)。「切断」ボタンで表示中の画面を切り離せます (VNC サーバー自体は起動したまま。再接続は右上の「更新」ボタンかタブの開き直し) |
| バックアップ/復元 | `/iso` 内の Clonezilla Live ISO をループバックブートして無人実行するパーティション単位のバックアップ・復元。ISOのWebダウンロードにも対応。Clonezilla セットアップカードでは、antix-clonezilla 同梱スクリプトによる検出表示・セットアップ・最新版ISO取得・解除と、手動起動エントリ/ヘルパーの設置状態表示を行えます |
| Timeshift | rsync/btrfs モードでのスナップショット作成・一覧・削除・復元、除外設定、cronスケジュール設定。導入もWebから実施可能 |
| アプリ/設定 | Google Chrome (IceWM ツールバー登録を含む) / Edge / Thunderbird / LibreOffice / VLC / SSH のインストール、日本語入力 (IBus+Mozc+フォント) の設定、その直下の antiXアップデータ後の日本語入力修復 (ibus/音量アイコン消え対策の同梱スクリプト)、ゴミ箱のエラー解消、LibreOffice 日本語化、Conkyを起動しない設定、NumLock有効化、Bing壁紙 (feh/zzzfm、ログイン時も維持されるよう wallpaper-list.conf 等の保存先へも反映)、デスクトップショートカット (Chrome/Calc/Writer/Impress/シャットダウン/再起動/サスペンド/Wi-Fi設定)、Ventoy-UI の導入・起動、ノートPCで画面を閉じたときの動作設定 (何もしない / ロックする / シャットダウンする / サスペンドする。acpid の場合は `lid-action.sh` + `LID_ACTION`、systemd の場合は `HandleLidSwitch`)、サスペンドからの復帰時にロックしない設定 (`LOCK_SCREEN=false`、antiX/acpid専用。蓋閉じサスペンド自体は設定しない)、電源ボタンを押したときの動作設定 (シャットダウン / サスペンド / メニューを表示する。acpid の場合は `/etc/acpi/powerbtn.sh` + `/etc/default/acpi-support` の `POWERBTN_ACTION`、systemd の場合は logind の `HandlePowerKey`。「メニューを表示する」は acpid のみで、ログイン中のセッションにセッション終了メニューを表示する)、起動時のudev-settle待ち短縮 (QEMU/KVMのRTC tickタイムアウト対策、85-hwclock.rules を空ファイルで上書きし削除で戻せる)、SSHセキュリティ (Tailnet内限定 / 無効化) |
| AIブラウザ | OpenCode Desktop の導入 (CLI導入・runitサービス化 (起動監視・自動復旧付き)・Tailscale Serve 3379 公開) と URL 表示・ペアリングリンク発行・パスワード確認・サービス再起動 (応答確認付き)、VNC同時表示 (このPCの実画面を x11vnc/noVNC (Tailscale Serve 6081) で配信し、OpenCode (左) + 画面 (右) の分割ページを開く)、DeepAI Code の導入 (公式 .deb `deepai-code-desktop` をダウンロードし SHA512 を検証して apt 導入し、このPCのデスクトップセッションで起動。画面は実機 / 「リモート操作」タブの noVNC で確認。Web UI を持たないため Tailscale Serve での公開はしない) |
| antiX-UI一括管理 | Tailnet内で稼働中の antiX-UI / ubuntu-UI を自動検出して一覧表示。ピン留めしたサーバーをページ上部に固定表示 |
| システム操作 | antiX-UIのリフレッシュ・再起動・アップデート (セルフアップデート)、PC本体の再起動・シャットダウン |

![ロゴ画像](image-ph.png)

### バックアップ/復元について

`/iso` に保存した Clonezilla Live ISO を GRUB ループバックブートで起動する無人バックアップ/復元機能です。

- **パーティションのみ対応**（LVMは非対応）
- 事前に**保存用パーティション**を用意し、**`/iso` にマウント**しておく必要があります (記事の「後半にISOパーティションを作成」、または「GRUB編集」タブの「/iso 状態」カードから作成予約できます)
- `clonezilla-live-*.iso` を `/iso` 直下に配置しておきます（Web画面からダウンロードすることも可能）
- 実行すると `/etc/grub.d/40_custom` に無人実行用エントリを生成し、`grub-reboot` で次回起動のみ Clonezilla Live を起動します
- 初回実行時に `GRUB_DEFAULT=saved` へ自動変更されます
- 復元では保存先パーティション内のバックアップイメージを選択できます
- **Secure Boot非対応**のため、無効化しておく必要があります

### 同梱アプリ

| アプリ | 同梱ソース | インストール先 | 内蔵ポート | 表示 |
|--------|-----------|---------------|-----------|------|
| selfcode | `selfcode/` | `~/workspace/selfcode/selfcode-main` | 3339 | 右ペイン (`/selfcode/` プロキシ) |
| Disk Manager | `diskmanager/` | `~/workspace/diskmanager/diskmanager-main` | 3361 | 右ペイン (`/diskmanager/` プロキシ) |
| selfEx | `selfex/` | `~/workspace/selfex/selfex-main` | 3362 | 右ペイン (`/selfex/` プロキシ) |
| VM Manager | `vmmanager/` | `~/workspace/vmmanager/vmmanager-main` | 8090 | 右ペイン (`/vmmanager/` プロキシ、noVNC 同梱) |
| Easy LXD | `easylxd/` | `~/workspace/easylxd/easylxd-main` | 3329 | 右ペイン (`/easylxd/` プロキシ) |
| Ventoy-UI (v0.7.1) | `ventoyui/` | `~/workspace/ventoyui/ventoyui-main` | 3363 | 別タブ (Tailscale Serve) |

データ置き場もすべて `~/workspace` 配下に統一しています。

| 用途 | 置き場 |
|------|--------|
| selfcode の設定・メモ・beacon データ | `~/workspace/selfcode/data/` |
| LXD 共有データ (コンテナへマウント) | `~/workspace/lxd-data/` |
| LXD ストレージプール | `~/workspace/easylxd/lxd-pool/` |
| libvirt の default プール | `~/workspace/vmmanager/vm/` |
| Ventoy ダウンロード先 | `~/workspace/ventoyui/ventoy/` |

同梱スクリプト置き場 (`iso-tools/`):

| スクリプト | 内容 |
|-----------|------|
| `iso-tools/antix-resize/` | ディスク後半に /iso パーティションを作成する予約スクリプト一式 (initramfs フック込み) |
| `iso-tools/antix-clonezilla/` | Clonezilla ISO の検出・検証・GRUB 手動エントリ登録・自動バックアップ/復元ヘルパー設置スクリプト |

**更新の流れ**: このリポジトリのソースを修正してコミット → 各環境で `git pull` (または UI のセルフアップデート) → `sudo bash setup.sh` を実行すると、同梱ソースがインストール先へ自動同期され、各サービスが再起動します。個別に反映したい場合は各タブの「アップデート」ボタン (`sync-*.sh`) を使ってください。`node_modules` / `venv` / `logs` / 生成された設定・シークレットは保持され、外部リポジトリへの取得は行いません。

### Easy LXD / VM Manager について (antiX 向け)

- **Easy LXD**: Ubuntu版は snap 版 LXD 前提ですが、antiX/Debian では **apt 版 LXD** (`apt-get install lxd`) を導入し、`lxd` / `lxcfs` を runit サービスとして登録します。LXD を導入できない環境では UI のみ導入し、LXD 未接続のエラー表示で分かるようになっています。
  - 開発テスト環境 (ネストVM + cgroup v1) では、コンテナの作成・一覧・削除までは確認できましたが、コンテナ起動直後に停止してしまう現象がありました。apt 版 LXD 5.0 と cgroup v1 環境の組み合わせの問題と考えられます。実機 (cgroup v2) 環境では再確認が必要です。
- **VM Manager**: `libvirt-daemon-system` + QEMU を apt で導入します。`libvirtd` は `virtlogd` / `virtlockd` と併せて単体の runit サービスとして登録します。外側のネットワークと virbr0 のサブネットが衝突するネストVM環境では、既定ネットワークのサブネットを自動で付け替えます。

## インストール

### 前提条件

- antiX Linux 26 (Debian trixie、初期化システム runit) がインストール済み
- Tailscale がインストール済み (未導入の場合は後述の `antix-sv.sh` が導入します)

### antiX インストール直後なら下記で一気に（推奨）

```bash
wget https://raw.githubusercontent.com/hirogura/antixui/main/antix-sv.sh
bash antix-sv.sh
```

`antix-sv.sh` は以下を自動で実行します:

1. タイムゾーンを JST (`Asia/Tokyo`) に設定
2. `apt update` / `apt upgrade` でパッケージを最新化（debconf 質問は自動回答でスキップ）
3. Tailscale のインストールと runit サービス登録、接続（authkey があれば入力して自動接続、なければブラウザ認証）
4. git インストールと、antiX-UI リポジトリのクローン (`~/workspace/antixui/antixui-main`)
5. `setup.sh` による antiX-UI のインストール

なお、antiX 標準の「antiXアップデータ」(GUI、dist-upgrade) で先にシステムを最新化してから導入しても構いません (順序は問いません。導入後の更新は「パッケージ管理」タブの両方のボタンから行えます)。

### 自動インストール (通常)

```bash
# git が無い環境では先に入れる
sudo apt update && sudo apt install -y git
git clone https://github.com/hirogura/antixui.git
cd antixui
sudo bash setup.sh
```

オプション:

```bash
sudo bash setup.sh --branch test    # （互換用に受け付けますが、展開はローカルコピーで行います）
sudo bash setup.sh --no-restart     # デプロイのみ行い、再起動は手動で実施
```

スクリプトは以下を自動で実行します:

1. 依存パッケージ（Python 3 / venv / git / curl / ConnMan / python3-dbus / python3-gi）のインストール
2. sudoers の設定 (プライマリユーザーが管理コマンドをパスワードなしで実行可能。専用ユーザーは作成しません)
3. 旧 antixui の残骸 (systemctl shim / sysvinit サービス) の削除
4. このディレクトリのソースを `~/workspace/antixui/antixui-main` へ展開（GitHub から取得しません。既存の `venv` と `fleet_pins.json` は保持）
5. Python 仮想環境の作成（`--system-site-packages` で ConnMan エージェント用 dbus/gi を流用）と依存インストール
6. runit サービス (`/etc/sv/antixui` + `/etc/service/antixui`) の作成・起動。サービスはプライマリユーザー権限 (`setpriv`) でポート 3355 (127.0.0.1 のみ) で待受
7. tailscaled の runit 登録 (未登録の場合) と `tailscale serve` の設定 (HTTPS:3355)
8. 同梱アプリのソースをインストール先へ同期 (インストール済みのものだけ)

導入後は「アプリ/設定」タブから、記事の手順に沿って **日本語入力のインストール** と **antiXアップデータ後の日本語入力修復** を実行し、再起動してください (antiX アップデータ後に ibus / 音量アイコンが消える症状はこの修復で直ります)。

任意の設定 (同じ「アプリ/設定」タブから行えます):

- ゴミ箱のエラー解消 / LibreOffice 日本語化 / Conkyを起動しない / NumLock 有効化
- Google Chrome など各アプリのインストールとデスクトップショートカット作成
- Bing壁紙の有効化
- 「GRUB編集」タブの「GRUBメニューの表示時間」で 1 秒などに設定 (記事の推奨設定)

バックアップ/復元機能を使う場合のみ、追加で作業が必要です (通常の導入には不要です):

1. 「GRUB編集」タブの「/iso 状態」カードから /iso パーティションを作成予約する (または記事の手順で手動作成)
2. 再起動して /iso をマウントさせる
3. 「バックアップ/復元」タブで Clonezilla ISO を取得し、Clonezilla セットアップを実行する

### アクセス

Tailscale ネットワーク内のブラウザから:

```
https://YOUR-TAILSCALE-HOSTNAME:3355
```

※LANからはアクセス不可。Tailscale内からのみアクセス可能。

## アンインストール

```bash
git clone https://github.com/hirogura/antixui.git
cd antixui
sudo bash uninstall.sh
```

以下のものが削除されます:

- runit サービス (antixui)
- sudoers 設定 (プライマリユーザー用の `/etc/sudoers.d/<user>-nopasswd`)
- アプリケーション (`~/workspace/antixui/antixui-main`)
- Tailscale serve 設定 (HTTPS:3355)
- 旧 systemctl shim があればそれも削除します

同梱アプリのインストール先 (`~/workspace/selfcode` など) とログは削除しません。

## サービス管理

```bash
# ステータス (root サービスの supervise/ok はユーザーで読めないため sudo 経由)
sudo env SVDIR=/etc/service sv status antixui

# 再起動
sudo env SVDIR=/etc/service sv restart antixui

# ログ
tail -f /var/log/antixui.log

# 停止
sudo env SVDIR=/etc/service sv stop antixui
```

## セキュリティ

- ポート3355は**Tailscale内のみ**で公開 (127.0.0.1 で待受し `tailscale serve` が TLS 終端)
- LANからはアクセス不可 (`tailscale serve` が外部リクエストを拒否)
- 専用ユーザーは作成せず、サービスはプライマリユーザー権限で起動します。管理操作は sudoers (NOPASSWD) 経由です
- なお、セットアップ時に対象サーバーの管理を容易にするため、UID 1000 の主ユーザーにはパスワードなし sudo が設定されます（不要な場合は `/etc/sudoers.d/<ユーザー>-nopasswd` を削除してください）
- OpenCode Desktop のパスワード表示は service.json から都度読むのみで、ログには出しません (リモート操作の noVNC には認証情報を保存しません)

## アーキテクチャ

```
[ブラウザ (Tailscale内)]
    │
    ▼ HTTPS:3355
[Tailscale Serve] ← TLS終端
    │
    ▼ HTTP:127.0.0.1:3355
[FastAPI (antiX-UI)]
    │
    ├── psutil (システム情報)
    ├── runit (sv) / sysvinit (サービス管理)
    ├── apt / dpkg (パッケージ管理・ロック解除)
    ├── ss / lsof (リッスンポート検出)
    ├── ConnMan / connmanctl + D-Bus agent (Wi-Fi管理)
    ├── lsblk / mount / LVM (ディスク情報。操作は Disk Manager 連携)
    ├── grub関連ファイル / wget (GRUB編集・ISOダウンロード)
    ├── Clonezilla Live ISO ループバックブート (バックアップ/復元)
    ├── Timeshift (スナップショット / cronスケジュール)
    ├── apt / desktop-session / IceWM / cron (アプリ・壁紙・蓋閉じ・NumLock設定)
    ├── Tailscale API (antiX-UI一括管理)
    ├── WebSocket + PTY (永続ターミナルセッション)
    ├── /selfcode/       → selfcode (同梱、HTTP/WebSocket 中継)
    ├── /diskmanager/    → Disk Manager (同梱、HTTP/SSE 中継)
    ├── /selfex/         → selfEx (同梱、HTTP/WebSocket 中継)
    ├── /vmmanager/      → VM Manager + noVNC (同梱、SSH WS/websockify 中継)
    ├── /easylxd/        → Easy LXD (同梱、HTTP/SSE/WebSocket 中継)
    ├── 画面表示         → noVNC (x11vnc/websockify → 実画面 :0、Tailscale Serve :6081)
    ├── OpenCode Desktop → 導入と URL/ペアリンク/パスワード表示、再起動、VNC同時表示 (配信自体は下記)
    └── DeepAI Code      → 公式 .deb 導入 (ターミナル) とデスクトップセッションでの起動 (Serve 公開なし)
                          ※ どれも追加の公開ポートは不要

[別サービス・Tailscale Serve 経由]
    ├── Ventoy-UI :3363  (同梱ソースから導入、別タブで開く)
    ├── OpenCode :3379   (opencode serve --service へのプロキシ。antiX-UI とは別公開)
    └── VNC :6081        (VNC同時表示: noVNC へのプロキシ。antiX-UI とは別公開)
```

## 旧 antixui (v0.x) からの変更点

- systemd 前提の管理コードを runit 抽象化層 (`svc_*`) に置換。`systemctl` shim は不要になりました
- Wi-Fi を NetworkManager (nmcli) から ConnMan に変更 (旧版は nmcli 前提で antiX では動作しませんでした)
- 蓋閉じを systemd-logind から acpid (`LID_SLEEP`) に変更
- 連携アプリを GitHub 取得から同梱ソース (ローカルコピー) 導入に変更し、右ペイン埋め込み表示 (プロキシ) に統一
- GRUB の「次回起動時のみメニュー表示」の復元を systemd ユニットから runit の rc-local.d フックに変更
- インストール先を `/opt/antix-ui` から `~/workspace/antixui/antixui-main` に変更し、サービスを `/etc/init.d` から runit に変更

## 開発

```bash
git clone https://github.com/hirogura/antixui.git
cd antixui
sudo apt install -y python3-venv python3-pip   # venv 作成に必要
python3 -m venv --system-site-packages venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 3355 --reload
```

ブラウザで `http://127.0.0.1:3355` を開きます（開発時はプライマリユーザーで起動してください。一部の管理操作は sudo が必要です）。

## License

[MIT](LICENSE)
