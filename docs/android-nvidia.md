# Docker-AndroidとNVIDIA GPU

Android 14をKVMで起動し、AndroidのOpenGL ESとVulkanの描画に選択したNVIDIA GPUを使います。VM・コンテナ管理画面の「コンテナを作成」でAndroidを選ぶと、Windows VMやChromeと同じ画面から管理できます。

## 管理画面から使う

```sh
docker build -f containers/android-nvidia/Dockerfile -t windows-android-nvidia:local .
```

NVIDIAドライバーと同じバージョンのNVIDIA XorgモジュールがあるUbuntu x86-64のDockerホストが必要です。GPUを選択する場合はWebとMCP両サービスに `WINDOWS_ANDROID_GPU`（インデックスまたはUUID、初期値は `0`）を設定します。イメージを変更する場合は `WINDOWS_ANDROID_IMAGE` を設定します。

「起動して開く」で端末画面とHTMLの操作メニューを表示します。端末のデータとADBプロファイルは停止後も端末専用のDockerボリュームに保持されます。[音声・カメラとMCPの使い方](containers.md#chromeとandroidで音声カメラを使う)を参照してください。

ホストの再起動やドライバー更新で `/dev/dri/renderD*` や `card*` の番号が変わった場合は、管理画面か MCP から起動してください。現在の GPU デバイスとドライバーのマウントを照合し、必要に応じて既存のボリュームを引き継いでコンテナを再作成します。カスタム構成では適用済みのイメージと設定を使い、編集中の Compose ファイルは読み込みません。

外部と通信するには「インターネット設定」で個別NATを有効にするか、外部接続が有効なトポロジーに接続します。個別NATではDockerの組み込みDNSを使います。トポロジーに所属する場合は、Dockerの `dns` 設定でセグメントのルーターを指定します。いずれもDockerが生成した `/etc/resolv.conf` からAndroid Emulatorが自動検出します。作成済みの標準Androidは停止してから起動すると、データを保持したまま更新されます。

## ロック画面が反応しないとき

Android が消灯しても、エミュレーターからは消灯前の画面が届くことがあります。Web コンソールは表示中のタブで Android 本体の電源状態を確認し、端末を開いたときやタブに戻ったときにスリープ中なら画面を起こします。

1. 「消灯中」と表示されたら画面をタップするか、**画面を起こす** を押します。**電源** は点灯と消灯を切り替えます。
2. ロック画面を下から上へスワイプし、PIN などを求められたら端末の画面で直接入力します。再起動後の初回認証には設定済みの PIN が必要な場合があります。
3. MCP では `android_input` に対象の `endpoint_id` と `event={"key":"WakeUp"}` を渡し、`android_screen` で表示を確認します。画面の取得や読み取り専用ストリームだけで端末が起きることはありません。

復帰には Android の [KEYCODE_WAKEUP](https://developer.android.com/reference/android/view/KeyEvent#KEYCODE_WAKEUP) を使います。点灯中に再度送っても消灯しません。認証設定や消灯時間は変更しません。

## APKをインストールする

Androidを起動し、管理画面のAndroidカードか端末コンソールで「APKをインストール」を開きます。単体の `.apk` ファイル（512 MiB以下）を選び、「インストール」を押します。同じ署名の既存アプリをデータを保持して更新するときは「既存アプリを更新する」を選びます。

MCPでは `vm_inventory` でAndroidの `endpoint_id` を確認して、次のツールを使います。stdioと認証付きSSEで同じ手順です。

1. `android_apk_begin(endpoint_id, filename, size)` にファイル名とファイルサイズをバイト単位で渡します。
2. `file_write_chunk(endpoint_id, transfer_id, offset, data_base64)` で、`max_chunk` 以下のデータを順番に送ります。`offset` は最初が `0` で、次回は `next_offset` を使います。進捗は `file_status(endpoint_id, transfer_id)` で確認できます。
3. `android_install_apk(endpoint_id, transfer_id)` を呼びます。更新するときは `replace: true` を渡します。アップロード済みのAPKは、成功後または中止時に `file_discard(endpoint_id, transfer_id)` で削除します。

手元のファイルをコマンドから送る場合は、同じMCPツールを使う付属のクライアントも利用できます。Dockerホスト上で実行するときは `--ssh` を省きます。

```sh
uv run --locked --project console/mcp python console/mcp/files.py \
  --ssh vm-host install-apk <端末ID> ./app.apk
```

更新時は `--replace` を追加します。

### DockerホストでADBを直接使う

Dockerホストで端末を起動し、管理画面または `vm_inventory` でAndroidの端末IDを確認します。`<端末ID>` を置き換え、インストールするAPKを指定します。

```sh
device=$(docker ps --format '{{.Names}}' | awk '/^windows-console-.*-endpoint-<端末ID>$/ {print; exit}')
test -n "$device" && docker exec -i --user 1300:1301 --env HOME=/home/androidusr "$device" sh -ec '
  apk=$(mktemp /tmp/app.XXXXXX.apk)
  trap '\''rm -f "$apk"'\'' EXIT
  cat > "$apk"
  adb install "$apk"
' < ./app.apk
```

同じ署名のアプリをデータを保持したまま更新するには、`adb install -r "$apk"` を使います。

## 黒画面の修正

上流イメージをダイジェストで固定し、エミュレーターのランチャーを修正しています。上流のNVIDIA設定はウィンドウを無効にし、ANGLEのOpenGL ES経路を強制します。このホストでは、gfxstreamが生成したデスクトップGLSLをその経路でコンパイルできず、Android自身のスクリーンショットも黒くなりました。

修正後は選択したGPUでヘッドレスのNVIDIA Xorgを立ち上げます。gfxstreamのデスクトップGLSLはNVIDIAのデスクトップOpenGLコンテキストで処理します。エミュレーターのウィンドウが画面外に開いた場合は画面内へ移動します。管理コンソールにはエミュレーターの画面を配信します。KVMとレンダーデバイスへのアクセスはDockerの補助グループで付与するため、上流の `/etc/passwd` を書き換える処理も取り除いています。

## 確認

管理下のAndroidは、次のテストで管理画面、MCP入力、NVIDIA描画、スピーカー・マイクの波形、日本語IME、Webからのカメラ送信先と切り出し範囲を確認できます。

```sh
WINDOWS_CONTAINERS_E2E=1 WINDOWS_ANDROID_E2E=1 \
  uv run --locked --project console/mcp --with playwright python console/tests/container_e2e.py \
  ContainerE2E.test_android_console_wakes_sleeping_guest \
  ContainerE2E.test_android_management_screen_and_input \
  ContainerE2E.test_android_japanese_ime_commits_in_guest \
  ContainerE2E.test_browser_camera_stream_sends_jpeg_and_stops -v
```
