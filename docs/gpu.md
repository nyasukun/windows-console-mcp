# Windows VM と Chrome で GPU を使う

停止した端末の「GPU設定」か作成画面で GPU を有効にします。MCP では `vm_set_gpu(vm_id, enabled)` または `container_set_gpu(endpoint_id, enabled)` を使います。

## Chrome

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

## Windows VM

Windows 用に専用の PCI GPU を用意します。ホスト管理者が IOMMU を有効にし、GPU と同じ IOMMU グループにある同じ PCI スロットの全機能を `vfio-pci` に割り当てます。該当する `/dev/vfio/<グループ番号>` を、QEMU を起動するサービスユーザーまたはそのグループから読み書きできるようにします。Web と MCP の起動環境に同じ値を設定します。

```sh
export WINDOWS_VM_GPU_PCI=0000:65:00.0
```

アドレスは実際のデバイスに置き換えます。GPU は一度に 1 台の Windows VM が使用します。Chrome・Android と同時に利用するには、Windows 用の専用 GPU とホスト描画用の GPU の両方が必要です。

GPU を有効にして VM を起動し、Windows に GPU メーカーのドライバーをインストールします。デバイスマネージャーと `dxdiag` で認識を確認します。Web コンソールは QEMU の仮想画面を維持するため、加速したいアプリでは Windows の「設定 → システム → ディスプレイ → グラフィックス」で専用GPUを選び、アプリを再起動してタスクマネージャーの GPU エンジンを確認します。GPU に直結した出力の映像は Web コンソールに転送されません。[Linux VFIO](https://docs.kernel.org/driver-api/vfio.html)

### GPU の割り当てをテストする

専用 GPU を `vfio-pci` に割り当て、他の VM が使っていないときに実行します。テストは一時 VM で Web から GPU を有効にし、QEMU がホストと同じベンダーID・デバイスIDをゲストに提示することと、Web コンソールが開くことを確認します。続けて MCP から GPU を無効にし、再起動後の PCI 一覧を確認します。Windows ドライバーと描画処理は上記の手順で確認します。

```sh
WINDOWS_VM_GPU_E2E=1 WINDOWS_VM_GPU_PCI=0000:65:00.0 \
WINDOWS_E2E_ISO=/path/to/windows-11.iso \
  uv run --locked --project console/mcp --with playwright python -m unittest \
  console.tests.vm_management_e2e.ManagementE2E.test_real_vm_gpu_passthrough
```
