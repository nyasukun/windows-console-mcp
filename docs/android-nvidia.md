# Docker-AndroidとNVIDIA GPU

Android 14をKVMで起動し、AndroidのOpenGL ESとVulkanの描画に選択したNVIDIA GPUを使います。VM・コンテナ管理画面の「コンテナを作成」でAndroidを選ぶと、Windows VMやChromeと同じ画面から管理できます。

## 管理画面から使う

```sh
docker build -f containers/android-nvidia/Dockerfile -t windows-android-nvidia:local .
```

NVIDIAドライバーと同じバージョンのNVIDIA XorgモジュールがあるUbuntu x86-64のDockerホストが必要です。GPUを選択する場合はWebとMCP両サービスに `WINDOWS_ANDROID_GPU`（インデックスまたはUUID、初期値は `0`）を設定します。イメージを変更する場合は `WINDOWS_ANDROID_IMAGE` を設定します。

「起動して開く」で端末画面とHTMLの操作メニューを表示します。端末のデータとADBプロファイルは停止後も端末専用のDockerボリュームに保持されます。[音声・カメラとMCPの使い方](containers.md#chromeとandroidで音声カメラを使う)を参照してください。

外部と通信するには「インターネット設定」で個別NATを有効にするか、外部接続が有効なトポロジーに接続します。個別NATではDockerの組み込みDNSを使います。トポロジーに所属する場合は、Dockerの `dns` 設定でセグメントのルーターを指定します。いずれもDockerが生成した `/etc/resolv.conf` からAndroid Emulatorが自動検出します。作成済みの標準Androidは停止してから起動すると、データを保持したまま更新されます。

## ADBからAPKをインストールする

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
  ContainerE2E.test_android_management_screen_and_input \
  ContainerE2E.test_android_japanese_ime_commits_in_guest \
  ContainerE2E.test_browser_camera_stream_sends_jpeg_and_stops -v
```
