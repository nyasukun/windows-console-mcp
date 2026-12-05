# Chrome・Android・LinuxコンテナとトポロジーDNS

AndroidとNVIDIA GPUを使う場合は、[Docker-Androidの起動ガイド](android-nvidia.md)を参照してください。
Chrome と Windows VM の GPU は [GPU の設定](gpu.md)を参照してください。

Chromeコンテナはリモートブラウザー、Androidコンテナは端末画面、LinuxコンテナはWeb SSH端末を開けます。3種類ともWindows VMと同じトポロジーに接続でき、起動、停止、接続先の変更、削除をWebまたはMCPから操作できます。

## イメージを用意する

[インストール手順](install.md)でWindows Consoleが使える状態にしたあと、Ubuntu x86-64ホストのリポジトリ直下で実行します。Chromeのビルド時はGoogleの配布先へアクセスします。ChromeとLinuxの起動自体にKVMは不要です。

```sh
docker build -t windows-console-mcp:local .
docker build -f containers/Dockerfile --target browser -t windows-console-browser:local .
docker build -f containers/Dockerfile --target linux -t windows-console-linux:local .
docker build -f containers/android-nvidia/Dockerfile -t windows-android-nvidia:local .
uv sync --locked --project console/mcp
systemctl --user restart windows-html-console.service
# LAN SSE を使っている場合
systemctl --user restart windows-console-mcp-sse.service
```

イメージ名を変える場合は、WebとMCPの両方に `WINDOWS_BROWSER_IMAGE` または `WINDOWS_LINUX_IMAGE` を指定します。Linuxを初めて起動する際は、ホストの `ssh-keygen` でコンテナ固有の鍵を作ります。

既存トポロジーで初めてコンテナやDNSを使う場合は、接続中のVM・コンテナを停止してから、更新したイメージでネットワークを起動します。

## 最初のコンテナを作る

1. 「コンテナ」の「コンテナを作成」で名前と種類を選びます。単独でインターネットに接続する場合は、トポロジーを未接続のまま「インターネット接続を有効にする（個別NAT）」を選びます。
2. Windows VMや他のコンテナと通信する場合は、「ネットワークトポロジー」に重複しないプライベートIPv4セグメントを作ります。停止中のVMやコンテナを一覧または図からセグメントへドラッグします。「未接続の機器」へドロップすると離脱できます。「接続先を変更」からも同じ設定ができます。
3. 「起動して開く」を押します。Chromeではアドレス欄とタブ、Androidでは左の端末画面と右の「戻る」「ホーム」「履歴」など、LinuxではSSH端末を操作できます。
4. 未接続のVMとコンテナの個別NATは、停止してから「インターネット設定」で切り替えます。セグメント参加中はトポロジーの外部接続設定を使い、離脱すると個別の設定に戻ります。既存コンテナの個別NATの初期値は無効です。

Windows、Chrome、Android、Linuxでは、一覧の「起動して開く」から同じ手順で接続できます。起動中はログを表示し、接続できると画面またはSSH端末に切り替わります。起動に失敗した場合はログが残ります。接続後も、各コンソールのヘッダーから全画面、再接続、ログ、対象端末のMCP接続ガイドを開けます。「VM・コンテナ管理」を押すと同じ端末の管理項目へ戻ります。

「管理用サービス」ではWindows VMごとのファイル転送リレーを確認できます。トポロジーのルーター、DNS、透過プロキシと同様に、個別の移動や削除はできません。リレーは転送時に起動します。

リモートChromeのページは管理画面の表示領域に合わせて再レイアウトされます。上限は幅3840、高さ2160 CSSピクセルです。

### Linux SSH の tmux タブ

Linux のSSHコンソールを開くと `default` セッションに接続します。「新しいセッション」で独立した tmux セッションを作り、タブで移動します。タブを移動したりブラウザを閉じたりしても、同じコンテナが稼働中ならシェルや実行中の処理が残ります。たとえば `Ctrl-b c` でウィンドウを作り、`Ctrl-b %` でペインを左右に分割できます。コンテナ停止時には tmux のプロセスも終了します。

既存の Linux コンテナに tmux がない場合は、従来のSSH画面に接続します。稼働中のコンテナのパッケージ管理で tmux を追加するか、新しい Linux イメージを使って Compose をビルドし直してください。自分で作るセッション名には英数字、アンダースコア、ハイフンなどを使用できます。

停止と再起動ではLinuxのファイルとインストール済みパッケージ、Chromeのプロファイルを保持します。「削除」でコンテナのデータも消えます。Chromeは専用のユーザープロファイルを持ち、画面を転送します。実行時はChrome内蔵のサンドボックスを無効にし、Docker側で非root、権限の削減、他のコンテナから分離したネットワーク名前空間を使用します。LinuxのSSHとChromeの制御ポートはコンテナ内部のループバックにあり、ホストにTCPポートを公開しません。

## ChromeとAndroidで音声・カメラを使う

コンソールで「音声・カメラ」を開き、使うデバイスを選びます。「スピーカー」はコンテナの音を手元で再生します。「マイク」と「カメラ」は、許可した手元の入力をコンテナに送ります。もう一度押すかコンソールを閉じると停止します。マイクとカメラはHTTPSまたはlocalhostで開いてください。Chromeでは先に対象サイトを開きます。マイクやカメラを接続すると、選択中のタブで開いているサイトにデバイスの利用が許可されます。別タブで使うときは対象タブで接続し直してください。

ChromeとAndroidはそれぞれのコンテナ内に専用の音声デバイスを持ちます。「音声対応版に更新するには」と表示されたら、管理画面からChromeコンテナを停止して起動してください。ビルド済みの音声対応イメージに切り替わり、Chromeのプロファイルは保持されます。カスタムChromeは、新しいベースイメージから「ビルドして適用」を実行してください。

カメラは端末ごとにホストのV4L2ループバックデバイスを割り当てます。例えば未使用の `/dev/video20` と `/dev/video21` を用意します。

```sh
sudo modprobe v4l2loopback devices=2 video_nr=20,21 exclusive_caps=1,1
```

管理データディレクトリの `camera-devices.json`（デフォルトは `state-managed/camera-devices.json`）に、`vm_inventory` で取得した端末IDとデバイスパスを登録します。

```json
{
  "1234567890ab": {"front": "/dev/video20", "back": "/dev/video21"}
}
```

Androidではレンズごとに異なるデバイスを割り当てます。Chromeは端末IDにデバイスパスを直接指定します。Androidでデバイスパスを直接指定する従来の設定は前面に割り当てられます。設定後に端末を停止して起動します。

両レンズを割り当てた構成では、Android Emulator 37.3の `webcam` モードが起動時に1台だけ登録するため、前面は `environment` モードから2台目のV4L2デバイスを読み取ります。

Androidコンソールで「音声・カメラ」を開き、「カメラの送信先」で「前面」「背面」「両方」を選んでから「カメラ」を押します。Androidアプリでは対応するカメラに切り替えます。送信先を変えるときは、一度カメラを停止してください。映像を中央で4:3に切り出し、送信範囲をWeb側にプレビューします。Chromeでも同じ送信範囲をプレビューできます。カメラ入力の送信が止まると仮想カメラは黒画面を返します。

### MCPからストリーミングする

[SSEサーバー](../console/README.md#lan-から-sse-で接続する)を起動し、対象端末の `container_media(endpoint_id)` を呼び出します。各チャンネルの `available` とWSSの `url` が返ります。証明書を検証し、接続時にMCPと同じ `Authorization: Bearer …` ヘッダーを付けます。バイナリWebSocketの接続を開いたまま順次読み書きします。

| チャンネル | 方向 | 形式 |
|---|---|---|
| `speaker` | デバイスから受信 | 48 kHz・モノラル・符号付き16ビットのリトルエンディアンPCM |
| `microphone` | デバイスへ送信 | 同じPCM。20 msごとに1,920バイトを送信 |
| `camera` | デバイスへ送信 | 1メッセージに1枚のJPEG（640×480推奨、256 KiB以下、15 fps目安） |

マイクとカメラはそれぞれ1接続が入力を占有します。Webで接続中のデバイスをエージェントに渡すには、先にWebの該当ボタンで停止します。

Androidの `camera` には、使える送信先が `targets` に、各送信先のWSS URLが `urls` に入ります。`front` は前面、`back` は背面、`both` は両方へ同じフレームを送ります。

MCPからリモートChrome内のサイトにデバイス使用を許可するには、`browser_tabs` で得たタブIDを、マイクまたはカメラのWSS URLの `?tab_id=<タブID>` に指定します。そのタブで開いているサイトにストリーム接続中だけ利用を許可します。別のサイトへ移動したらストリームを開き直してください。Playwright側で権限を管理する場合は、`BrowserContext.grant_permissions` を使い、`tab_id` を付けずにストリームへ接続できます。

## ComposeとDockerfileを編集する

Docker Composeプラグインが入ったホストで操作します。停止中のコンテナのカードから「Compose / Dockerfile」を開くと、コンテナ専用の `compose.yaml` と `Dockerfile` が作られ、ファイルのパスが表示されます。ホストのエディターで編集して保存し、「ビルドして適用」を押してからコンテナを起動します。ChromeやSSHの接続を保つため、生成されたDockerfileのベースイメージと起動処理を使います。

```yaml
services:
  endpoint:
    build:
      context: .
      dockerfile: Dockerfile
    environment:
      APP_MODE: development
    cpus: 2
    mem_limit: 2g
```

`endpoint` サービスで `build`、`image`、`environment`、`command`、`cpus`、`mem_limit` を編集できます。ビルドのコンテキストは編集用ディレクトリです。ネットワーク、マウント、権限は管理側が設定します。適用するとコンテナの書き込み層を作り直します。Linuxの `/root` とChromeのプロファイルは保持されます。追加パッケージはDockerfileに記述してください。

## Chromeのページを操作する

アドレス欄の左にある「戻る」「進む」「再読み込み」で、選択中のChromeタブを操作できます。履歴はタブごとに保持され、移動先がない場合は「戻る」または「進む」が無効になります。

## Chromeにセッションを取り込む

対象のサイトをChromeコンテナのタブで開き、「セッションを取り込む」を選びます。表示されたオリジン（スキーム・ホスト・ポート）を確認して、JSONを貼り付けます。Cookie、`localStorage`、`sessionStorage` は必要な項目だけ指定できます。取り込み後は、「再読み込み」を押すと、サイトが新しい値を読み込みます。

```json
{
  "cookies": [{"name": "session", "value": "取得した値", "path": "/", "httpOnly": true, "secure": true, "sameSite": "Lax"}],
  "localStorage": {"theme": "dark"},
  "sessionStorage": {"workspace": "demo"}
}
```

Cookieの `domain` を指定する場合は、開いているタブと同じホストを指定します。`secure` なCookieはHTTPSサイトで使います。`sessionStorage` は取り込んだタブに保存されます。入力値は管理台帳に保存されません。

## Chromeでテキストを選択・コピーする

リモート画面上でドラッグすると範囲を、ダブルクリックすると単語を選択できます。選択したテキストは「選択テキストをコピー」、Ctrl+C、または⌘Cでコピーします。クリップボードへの書き込みをブラウザがブロックした場合は、表示されたテキストを手動でコピーできます。パスワード欄の選択は取得しません。

ChromeとAndroidでは、リモート画面の入力欄をクリックすると手元の日本語IMEで入力できます。変換中の文字はクリックした位置の近くに表示され、確定した文字がリモートの入力欄に反映されます。Androidで日本語などを入力するときは、確定した文字列をAndroid側のクリップボード経由で貼り付けます。

## Chrome拡張機能をインストールする

Chromeの「拡張機能」から、`manifest.json` を含むManifest V3のZIPを選んで「インストール」を押します。ZIPは最大8 MiBで、展開後は最大32 MiBです。拡張機能にポップアップがある場合は「拡張機能を開く」からタブで開けます。ページ上で動く拡張機能は、その拡張機能の対象ページを開いて確認します。

「管理ページを開く」で `chrome://extensions/` を開くと、開発者モードの切り替えや、拡張機能の有効化・無効化ができます。この構成でのインストール経路はZIPです。拡張機能はコンテナのChromeプロファイルごとに保持されます。

既存コンテナで使うにはChromeイメージを再ビルドしてから、そのコンテナを停止・起動します。ComposeでカスタマイズしたChromeコンテナは、更新されたベースイメージで「ビルドして適用」を実行してから起動します。

## DNS名を設定する

1. つなぐ機器のIPv4を確認します。ChromeとLinuxの固定IPはVM管理とトポロジー図に表示されます。Windows VMのIPv4はゲスト内で確認できます。
2. トポロジーの「DNS 設定」でDNSを有効にし、たとえば `app.example.test` とLinuxコンテナのIPv4を指定します。変更する際は、そのトポロジーのVMとコンテナを先に停止します。
3. 「ネットワークを起動」または接続先のVM・コンテナの起動で、ルーターとDNSコンテナが起動します。WindowsはDHCPでルーターのDNSを受け取り、ChromeとLinuxは同じセグメントのルーターをDNSに使います。
4. Linuxで `python3 -m http.server 8080 --bind 0.0.0.0` を実行し、同じトポロジーのChromeやWindowsから `http://app.example.test:8080/` を開くと確認できます。Windows上のサーバーへ接続する場合も、Windowsがそのセグメントのアドレスで待ち受け、Windows側で該当ポートが許可されていれば同じ手順で接続できます。

DNSの変更対象はIPv4のAレコードです。ポートはURLで指定します。透過プロキシを有効にしたトポロジーでは、ローカルDNSレコードにない名前は上流DNSへ問い合わせます。DNSレコードで参照しているコンテナは、先にレコードを変更することで移動・削除できます。

## MCP で操作する

`vm_inventory` の `endpoints` から `endpoint_id`、`topologies` から `topology_id` を確認します。下記のIDは自分の環境のものに置き換えます。

| 操作 | ツール |
| --- | --- |
| コンテナを作成 | `container_create(name, kind, topology_id, segment, internet_enabled)`。種類は `browser`、`android`、`linux` |
| 起動・接続のログ | Windowsは `vm_logs(vm_id)`、コンテナは `container_logs(endpoint_id)` |
| Androidを操作 | `android_screen` で画面を確認し、`android_input(endpoint_id, event)` に `{"key":"GoHome"}`、`{"x":200,"y":400}`、`{"text":"日本語入力"}` などを渡す。スワイプは `android_swipe` |
| 音声・カメラ | `container_media(endpoint_id)`。ChromeとAndroidのストリームを取得 |
| 電源・接続先・削除 | `container_start`、`container_stop`、`container_set_network`、`container_delete` |
| 個別NAT | `container_set_internet(endpoint_id, enabled)` |
| Composeの編集と適用 | `container_prepare_project(endpoint_id)`、`container_apply_project(endpoint_id)` |
| Chromeのタブ | `browser_tabs`、`browser_new_tab`、`browser_close_tab` |
| Chromeを操作 | `browser_navigate`、`browser_screen`、`browser_input`。操作するタブの `tab_id` を指定 |
| Chromeの履歴と再読み込み | `browser_history(endpoint_id, tab_id, action)`。`action` に `back`、`forward`、`reload` を指定。省略すると戻る・進むの可否を取得 |
| Chromeのセッション取り込み | `browser_import_session(endpoint_id, tab_id, origin, data)`。上のセッションJSONを `data` に指定 |
| 選択テキスト取得 | `browser_selection(endpoint_id, tab_id)` |
| DevTools | `browser_devtools(endpoint_id, tab_id, method, params)`。継続セッションやイベント購読には下記のPlaywright接続を使用 |
| Chromeの開発者モード | `browser_extension_developer_mode(endpoint_id, tab_id, enabled)`。対象タブで `chrome://extensions/` を開いておく |
| 拡張機能の一覧・追加・削除 | `browser_extensions`、`browser_extension_install`、`browser_extension_remove`。ZIPはBase64で渡し、既存IDを指定するとソースを置換 |
| 拡張機能の修正・検証 | `browser_extension_source` でファイルの一覧と内容を確認し、`browser_extension_edit` で更新。 `browser_extension_activate` で指定タブ上のアクションを実行 |
| Linuxでコマンドを実行 | `linux_exec(endpoint_id, command, timeout)`。SSH経由で標準出力・標準エラー・終了コードを取得 |
| Linuxのtmuxタブを操作 | `linux_tmux_sessions` で一覧、`linux_tmux_create` で作成、`linux_tmux_capture` でアクティブペインを取得、`linux_tmux_send` で文字を入力。Webと同じセッションを操作します |
| DNSと電源 | `vm_topology_dns_save(topology_id, records)`、`vm_topology_power(topology_id, running)` |

DNS保存の例です。`records: null` でDNSを無効にできます。

```json
{
  "topology_id": "TOPOLOGY_ID",
  "records": [{"name": "app.example.test", "address": "10.40.0.14"}]
}
```

### 外部エージェントからPlaywrightで接続する

[SSE接続](../console/README.md#lan-から-sse-で接続する)を構成した環境で、対象のChromeコンテナを起動し、MCPの `browser_playwright_connection(endpoint_id)` を呼び出します。返る `cdp_url` には、MCPと同じBearerトークンを付けて接続します。自己署名証明書を使用している場合は、ホストの公開証明書を `NODE_EXTRA_CA_CERTS` で指定してからPlaywrightを起動します。

```python
import os
from playwright.sync_api import sync_playwright

with sync_playwright() as playwright:
    browser = playwright.chromium.connect_over_cdp(
        os.environ["WINDOWS_CHROME_CDP_URL"],
        headers={"Authorization": "Bearer " + os.environ["WINDOWS_MCP_TOKEN"]},
    )
    page = browser.contexts[0].new_page()
    page.goto("chrome://extensions/")
    print(page.title())
    page.close()
    browser.close()
```

WebとPlaywrightは同じChromeプロファイルを使います。この接続はPlaywrightのCDP方式です。Playwright独自プロトコルとの差異は公式のAPI説明を参照してください。[PlaywrightのCDP接続](https://playwright.dev/python/docs/api/class-browsertype#browser-type-connect-over-cdp)

## E2Eを再実行する

上記の3イメージと、ホスト側のChromeが必要です。テストは一時的な台帳と専用のトポロジーを作成します。

```sh
WINDOWS_CONTAINERS_E2E=1 uv run --locked --project console/mcp --with playwright \
  python console/tests/container_e2e.py -v
```

Windowsの検証も行う場合は追加でWindows 11 x64 ISOを用意し、テスト用のHTTPサーバーをビルドします。隔離したWindowsインストーラー環境のファイアウォールを検証時だけ無効にし、別セグメントのChromeでHTTP応答とWindows側のDNS解決を確認します。

```sh
fixture=$(mktemp -d)
docker run --rm --network none --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$PWD/console/tests/fixtures,target=/src,readonly" \
  --mount "type=bind,source=$fixture,target=/out" \
  -e CGO_ENABLED=0 -e GOOS=windows -e GOARCH=amd64 -e GOCACHE=/tmp/go-build \
  golang:1.25 go build -ldflags="-s -w" -o /out/WINHTTP.EXE /src/winhttp.go
WINDOWS_CONTAINERS_E2E=1 WINDOWS_E2E_WINHTTP="$fixture/WINHTTP.EXE" \
  WINDOWS_E2E_ISO=/path/to/windows-x64.iso \
  uv run --locked --project console/mcp --with playwright python console/tests/container_e2e.py -v
```
