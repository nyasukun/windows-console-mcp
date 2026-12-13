# Windows VM の描画と Chrome の GPU 設定

## Windows VM

Windows VM は QEMU の標準 VGA で CPU 描画します。Web コンソールにはこの仮想ディスプレイを表示します。以前に専用 GPU を有効にした VM も、作成済みのディスクをそのまま使って次の起動から CPU 描画になります。

## Chrome

停止した Chrome コンテナの「GPU設定」か作成画面で GPU を有効にします。MCP では `container_set_gpu(endpoint_id, enabled)` を使います。

[Chrome イメージ](containers.md#イメージを用意する)を更新してください。ホストの NVIDIA ドライバーとユーザー空間ライブラリを同じバージョンにそろえ、`nvidia-smi -L` が成功することを確認します。Web と MCP の起動環境に同じ `WINDOWS_BROWSER_GPU` を設定します。設定値は NVIDIA の GPU インデックスまたは UUID で、既定値は `0` です。

Chrome は選択した NVIDIA GPU の Vulkan ドライバーを読み込みます。起動時に DevTools から実際のレンダラーを確認します。起動ログの `Chrome GPU renderer:`、または Chrome の `chrome://gpu` で NVIDIA が使われていることを確認できます。Android と同じホスト GPU を選ぶ場合は両方の負荷がその GPU に掛かります。[Chromium のヘッドレス GPU 設定](https://chromium.googlesource.com/chromium/src/+/main/docs/gpu/using-gpu-hardware-in-headless-chrome.md)

ホストのドライバー更新後に NVML がバージョン不一致を報告し、現在ロード中のモジュールと同じバージョンのライブラリを別のディレクトリに保持している場合は、Web と MCP の起動環境に `WINDOWS_BROWSER_NVIDIA_FALLBACK_DIR` を指定できます。このディレクトリには信頼できる NVIDIA ライブラリ、Vulkan ICD の `nvidia_icd.json`、EGL ベンダーの `nvidia_egl.json` を配置します。EGL のファイル名はディストリビューションによって `10_nvidia.json` です。

```sh
cat /sys/module/nvidia/version
LD_LIBRARY_PATH="$WINDOWS_BROWSER_NVIDIA_FALLBACK_DIR" nvidia-smi -L
```

システム標準のライブラリで GPU を認識できる場合は、Chrome も標準のライブラリを使います。

Web コンソールと WebGL をまとめて確認するには、Chrome イメージのビルド後に次を実行します。代替ライブラリを使うホストでは、Web・MCP と同じ `WINDOWS_BROWSER_NVIDIA_FALLBACK_DIR` を指定します。

```sh
WINDOWS_CONTAINERS_E2E=1 WINDOWS_CHROME_GPU_E2E=1 \
  uv run --locked --project console/mcp --with playwright python -m unittest \
  console.tests.container_e2e.ContainerE2E.test_chrome_nvidia_webgl_and_console
```
