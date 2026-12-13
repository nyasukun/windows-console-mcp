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

## hermes_run の操作範囲

- Hermes は専用コンテナで起動し、端末の操作には Windows Console の限定 MCP を使います。MCP にはその呼び出しで指定した管理対象だけを渡します。
- 指定した管理対象は起動・停止でき、状態、ログ、画面を確認できます。ゲストへの入力や SSH・tmux は、個別NATが無効でトポロジーから切り離された端末で使えます。
- Hermes コンテナのネットワークはループバックだけです。推論はホストのブリッジが OpenAI または OpenRouter の固定 HTTPS エンドポイントに転送します。APIキーはホスト側の設定ファイルで保持します。コンテナからは専用のソース作業コピーと、その呼び出し用の Unix ソケットにアクセスできます。

## VM 管理画面から通話する

VM 管理画面の **Hermes と通話** → **通話を開始** を選択し、マイクを許可します。GPT Live と WebRTC で会話でき、発話の文字起こしが画面に表示されます。質問や依頼に推論が必要なときは Hermes に委譲され、GPT Live がその返答を伝えます。通話画面には音声モデルと推論モデルが表示されます。

初回はホストで2つの設定を行います。既に推論が設定済みの場合、最初のコマンドを `./console/hermes/setup.sh --update-image` に置き換えると、設定を保持して Hermes v1.0.3 を取得できます。どちらの API キーも端末上で非表示入力し、ホスト側に保管します。

```sh
./console/hermes/setup.sh
./console/hermes/setup.sh --gpt-live
```

- **推論**は OpenAI または OpenRouter の既存設定を使います。音声用のモデルは推論には指定できません。
- **通話**は既定で `gpt-live-1.1` を使います。GPT Live を利用できる OpenAI のプロジェクト API キーを入力してください。音声モデルは `--live-model` で指定できます。

通話には同じホストで稼働する [LAN 公開 MCP の HTTPS SSE サービス](../console/README.md#lan-から-sse-で接続する) が必要です。Web と SSE を同じユーザー、同じ `WINDOWS_CONSOLE_SERVICE_STATE` で起動してください。既存の systemd ユーザーサービスを更新した場合は、利用中の接続を終了してから次を実行します。

```sh
systemctl --user restart windows-console-mcp-sse.service windows-html-console.service
```

ホストは公開先の証明書を検証し、通話ごとに 1 本の認証済み MCP 接続を維持します。接続できない場合は通話を開始できません。MCP の認証トークンはホストに保持します。Hermes は推論のたびに専用コンテナで [windows-console スキル](../console/hermes/skills/windows-console/SKILL.md) を読み込み、公開 MCP の全ツールを利用できます。対象の指定やゲスト操作については公開 MCP と同じ権限があるため、操作する端末を明示してください。

マイクの音声は OpenAI に送信されます。[GPT Live のクライアント委譲](https://developers.openai.com/api/docs/guides/live-delegation)が発生すると、直近の発話、同じ通話でのやり取り、作成案、スキル本文、参照した画面やログなどのツール結果が Hermes の推論先に送信されることがあります。通話履歴は次の通話に引き継ぎません。

### 通話から Windows VM を作る

1. Windows のインストール ISO とテンプレートを管理画面で登録します。
2. 「Windows マシンを作って。ユーザー名は L U N A、パスワードなし」と話します。VM 名、テンプレート、ローカルユーザー名を通話画面の作成案で確認し、必要に応じて変更します。パスワードは通話で伝えないでください。
3. ネットワークの設定を確認し、**VM を作成** を押すと、同じ MCP 接続を通じて停止状態の VM が登録されます。既定では外部ネットワークに接続しません。**見送る** または通話終了で未確定の案を閉じます。確認画面は通話時の機能です。外部クライアントから直接 `vm_create` を呼ぶとすぐに登録されます。
4. VM 一覧の **起動して開く** から Windows のインストールを進めます。ユーザー名を指定した場合、初回セットアップ用の[応答ファイル](https://learn.microsoft.com/windows-hardware/customize/desktop/unattend/microsoft-windows-shell-setup-useraccounts-localaccounts-localaccount)にパスワードなしのローカル管理者を設定します。自動サインインは設定しません。ユーザー名を空欄にした場合は通常のセットアップを行います。

## 公開 MCP から Hermes のスキルを改善する

認証済み SSE または stdio のクライアントから、通話用スキルに継続的な操作手順を追加できます。モデルの重みは変更しません。ツール一覧が古い場合は再接続します。

| 順序 | MCP ツール | 渡す引数の例 |
| --- | --- | --- |
| 1. スキル本文と現在の版を確認 | `hermes_inspect` | `{}` |
| 2. 現在の動作を評価 | `hermes_evaluate` | `{"prompt":"Android の起動失敗を調べて","expected_tool":"container_logs"}` |
| 3. 改善案を保存せずに評価 | `hermes_evaluate` | `{"prompt":"Android の起動失敗を調べて","expected_tool":"container_logs","guidance":"Android 起動失敗時は再起動前に container_logs を確認する。"}` |
| 4. 確認した手順を追加 | `hermes_train` | `{"guidance":"Android 起動失敗時は再起動前に container_logs を確認する。","expected_revision":"手順1のrevision"}` |
| 5. 反映結果を確認 | `hermes_inspect` と `hermes_evaluate` | 手順 1 と 2 を繰り返す |
| 6. 必要に応じて直前の版に戻す | `hermes_rollback` | `{"expected_revision":"手順5のrevision"}` |

評価では設定済みの推論モデルを使用するため、利用料金が発生する場合があります。Windows VM と Chrome・Linux・Android コンテナの架空の一覧を使い、操作はすべて模擬します。返答は `answer`、選んだツールと引数の項目名は `actions` に入ります。`passed` は指定したツールをスキーマに合う引数で 1 回以上呼んだかどうかを示します。`expected_tool` を省くと `passed` は `null` です。

特定の値も判定するには `expected_arguments` を指定します。たとえば、次の引数で `hermes_evaluate` を呼ぶと、通話と同じ処理で整えた作成案のユーザー名が `LUNA` か確認できます。期待値は推論への指示に含めません。指定していない引数や操作順、返答の妥当性は別途確認してください。

```json
{
  "prompt": "Windows マシンを新しく作って。ユーザー名はルナ、L U N A、パスワードなし。",
  "expected_tool": "vm_create",
  "expected_arguments": {"username": "LUNA"}
}
```

追加内容は通話中でも次の推論から全利用者に反映されます。更新の競合時には `hermes_inspect` で読み直してください。追加手順の合計は UTF-8 で 8,192 バイトまでです。履歴は既定で `state-console/hermes/voice-training.json` に保存します。通話履歴は自動で学習に使いません。秘密情報や会話の全文は手順に含めないでください。

## AgentMail の組織キーを管理する

ホストで `AGENTMAIL_API_KEY` に組織の管理用キーを設定します。一覧には `api_key_read`、新規発行には加えて `api_key_create` が必要です。

```sh
./console/hermes/setup.sh --agentmail list
```

Hermes 用のキーを発行するには、次のコマンドを一度実行します。既存のキー一覧を全ページ取得してから、組織全体で `api_key_read` だけを使える `windows-console-hermes` を発行します。秘密値は既定でホストの `state-console/hermes/agentmail.json` に所有者だけが読み書きできる権限で保存します。[AgentMail の一覧 API](https://docs.agentmail.to/api-reference/api-keys/list) · [発行 API](https://docs.agentmail.to/api-reference/api-keys/create)

```sh
./console/hermes/setup.sh --agentmail create
```

発行途中の通信断などで `agentmail.pending` が残ると、重複発行を防ぐため次の発行を停止します。`--agentmail list` で発行結果を確認してください。`agentmail.pending` には作成時に一度だけ返される秘密値が入っている場合があります。

Hermes から一覧を確認するときは、`hermes_run` の呼び出しごとに `agentmail_keys` を指定します。キー名、ID、対象範囲、作成日時などのメタデータが推論プロバイダーに送られます。AgentMail への認証はホストが処理します。

```json
{
  "prompt": "AgentMail の組織内の API キーを一覧にしてください。",
  "agentmail_keys": true
}
```

## ソースを修正する

コード調査だけを依頼する場合は端末IDを省略できます。セットアップ時に、リポジトリのコミット済みソースを `state-console/hermes/workspace` に展開します。Hermes はこの作業コピーを編集できます。エージェントが編集した差分はホスト管理者がレビューし、正規のチェックアウトに適用して稼働中の Windows Console に反映します。

差分を確認するには、Windows Console のリポジトリ直下で次を実行します。サービスに `WINDOWS_CONSOLE_SERVICE_STATE` を指定した場合は同じ設定を使います。

```sh
hermes_state="${WINDOWS_CONSOLE_SERVICE_STATE:-$PWD/state-console}/hermes"
hermes_baseline=$(mktemp -d)
git archive "$(cat "$hermes_state/workspace-revision")" | tar -x -C "$hermes_baseline"
git diff --no-index "$hermes_baseline" "$hermes_state/workspace"
```

推論プロバイダーやキーを変更するときは `./console/hermes/setup.sh` を再実行します。既存の作業コピーは保持されます。MCP 接続済みなら次の `hermes_run` から新設定を使います。Hermes の更新時は Windows Console のバージョンを更新してから `./console/hermes/setup.sh --update-image` を実行します。[Hermes の MCP 設定](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp) · [Hermes の Docker 構成](https://hermes-agent.nousresearch.com/docs/user-guide/docker)

## ローカルで動作を確認する

Hermes のセットアップと Linux イメージのビルド後に実行します。一時 Linux コンテナと実版の Hermes を起動し、模擬推論 API が返すツール呼び出しで SSH コマンドを実行して作業コピーを編集します。テスト中の推論 API には模擬キーを使います。OpenRouter 側の設定を確認する場合は `WINDOWS_HERMES_E2E_PROVIDER=openrouter` を指定します。

```sh
uv run --locked --project console/mcp python -m unittest console.tests.hermes_e2e
```

通話は Chrome の模擬マイクとローカルの WebRTC 接続、実版の Hermes で確認できます。音声と推論の API はどちらもローカルで模擬するため、実際のキーは不要です。事前に `./console/hermes/setup.sh --update-image` でイメージを取得してください。

```sh
uv run --locked --project console/mcp --with playwright python console/tests/hermes_call_e2e.py
```
