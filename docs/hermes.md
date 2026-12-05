# Hermes Agent の運用

[インストール手順](install.md#hermes-agent-を導入する)で推論プロバイダーを設定したら、[Windows Console の MCP](../console/README.md) から `hermes_run` を呼び出します。stdio と認証済み SSE のどちらでも利用できます。

```json
{
  "prompt": "Linux のSSHが利用できるか確認し、停止中なら起動してください。default セッションで OS のバージョンを確認してください。",
  "endpoint_ids": ["1234567890ab"],
  "timeout_seconds": 180
}
```

1回の呼び出しで1件の作業を実行し、結果を返します。長い作業では、クライアント側のツール実行タイムアウトも `timeout_seconds` に合わせてください。操作対象のIDは管理画面または `vm_inventory` で確認できます。

## 操作範囲

- Hermes は専用コンテナで起動し、端末の操作には Windows Console の限定 MCP を使います。MCP にはその呼び出しで指定した管理対象だけを渡します。
- 指定した管理対象は起動・停止でき、状態、ログ、画面を確認できます。ゲストへの入力や SSH・tmux は、個別NATが無効でトポロジーから切り離された端末で使えます。
- Hermes コンテナのネットワークはループバックだけです。推論はホストのブリッジが OpenAI または OpenRouter の固定 HTTPS エンドポイントに転送します。APIキーはホスト側の設定ファイルで保持します。コンテナからは専用のソース作業コピーと、その呼び出し用の Unix ソケットにアクセスできます。

## ソースを修正する

コード調査だけを依頼する場合は端末IDを省略できます。セットアップ時に、リポジトリのコミット済みソースを `state-console/hermes/workspace` に展開します。Hermes はこの作業コピーを編集できます。エージェントが編集した差分はホスト管理者がレビューし、正規のチェックアウトに適用して稼働中の Windows Console に反映します。

差分を確認するには、Windows Console のリポジトリ直下で次を実行します。サービスに `WINDOWS_CONSOLE_SERVICE_STATE` を指定した場合は同じ設定を使います。

```sh
hermes_state="${WINDOWS_CONSOLE_SERVICE_STATE:-$PWD/state-console}/hermes"
hermes_baseline=$(mktemp -d)
git archive "$(cat "$hermes_state/workspace-revision")" | tar -x -C "$hermes_baseline"
git diff --no-index "$hermes_baseline" "$hermes_state/workspace"
```

推論プロバイダーやキーを変更するときは `./console/hermes/setup.sh` を再実行します。既存の作業コピーは保持されます。MCP 接続済みなら次の `hermes_run` から新設定を使います。Hermes の更新時は Windows Console のバージョンを更新してからセットアップを再実行します。[Hermes の MCP 設定](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp) · [Hermes の Docker 構成](https://hermes-agent.nousresearch.com/docs/user-guide/docker)

## ローカルで動作を確認する

Hermes のセットアップと Linux イメージのビルド後に実行します。一時 Linux コンテナと実版の Hermes を起動し、模擬推論 API が返すツール呼び出しで SSH コマンドを実行して作業コピーを編集します。テスト中の推論 API には模擬キーを使います。OpenRouter 側の設定を確認する場合は `WINDOWS_HERMES_E2E_PROVIDER=openrouter` を指定します。

```sh
uv run --locked --project console/mcp python -m unittest console.tests.hermes_e2e
```
