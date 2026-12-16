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

- `hermes_run` は専用コンテナで Hermes 標準の `hermes chat --skills windows-console` を実行します。チャットや通話と同じスキルと追加手順を使います。Web アプリの会話履歴や現在の画面は引き継ぎません。端末操作には限定 MCP を使い、`selected_devices` でその呼び出しに指定した管理対象だけを確認できます。
- 指定した管理対象は起動・停止でき、状態、ログ、画面を確認できます。ゲストへの入力や SSH・tmux は、個別NATが無効でトポロジーから切り離された端末で使えます。
- Hermes コンテナのネットワークはループバックだけです。推論はホストのブリッジが OpenAI または OpenRouter の固定 HTTPS エンドポイントに転送します。APIキーはホスト側の設定ファイルで保持します。コンテナからは専用のソース作業コピーと、その呼び出し用の Unix ソケットにアクセスできます。

## コンソール画面で Hermes と話す

Windows VM、Chrome、Linux SSH、Android のコンソール上部で **Hermes と画面共有** を押します。画面上のバーに **共有中** と目的の端末名、該当する場合はタブ ID の先頭または tmux セッション名が出たことを確認します。公式 Web アプリの小窓は最小化しても通話が続くので、そちらの通話は先に終了してください。

1. **操作を許可** をオフのまま、**マイク** で音声入力を開始し「次へボタンを丸で囲んで」と話します。短い回答と図が対象のそばに現れます。回答は読み上げません。**回答全文** で長い説明も読めます。文字入力とも併用できます。
2. 操作を任せるときだけ **操作を許可** をオンにします。クリックごとの確認はありません。機密情報を表示した画面では使用しないでください。明確な依頼は発話中でも処理を開始します。特に Windows で「タブキーを押して」「下矢印キーを押して」と明示すると、推論を待たずにそのキーを1回送り、操作後の画面を Hermes が確認します。
3. 「違う、左側」と話すか、入力欄で訂正を書き始めると、進行中の処理を切り、修正した指示と最新の画面で判断します。ゲストに直接入力する、マウスを動かす、スクロールするなどの手動操作も優先します。
4. すぐに止めるには **■ 停止** または **Esc** を使います。「止めて」でも停止できますが認識の遅延があります。停止すると操作の許可が外れます。押下中のボタンやキーは解放します。送信済みの入力や、起動した処理は取り消せません。
5. **↕** で操作バーを上下に移せます。新しい注釈と重なるときは可能なら自動で移動します。マイクボタンをもう一度押すと音声入力が終わります。**×** で共有を終了します。Chrome のリモートタブや tmux セッションの切り替え、ブラウザータブの非表示、端末の切断時にも共有が終了します。

| 対象 | 確認する範囲 | 操作 |
| --- | --- | --- |
| Windows VM | SPICE またはフレーム表示のゲスト画面 | クリック、ドラッグ、スクロール、キー、文字入力。文字列の送信にはゲストの補助ツールが必要です。 |
| Chrome コンテナ | 選択中のリモートタブのページ部分 | マウス、スクロール、キー、文字入力 |
| Android エミュレーター | 点灯を確認できた画面 | タップ、スワイプ、文字入力、戻る・ホームなどのキー |
| Linux コンテナ | SSH 端末で表示中の行。非表示属性の文字は除外します。 | 文字入力とキー。履歴をスクロールしている間は入力できません。 |

Windows Console に表示できる端末が対象です。操作元の PC のデスクトップ、未接続の実機スマートフォンや iOS、Linux のグラフィカルデスクトップを取り込む機能はありません。

### 画面と音声の扱い

- 画面共有を開くと、既存の Hermes イメージで専用のゲートウェイを起動し、共有中は再利用します。Windows Console の既存ポートで `/api/hermes/screen` に接続します。画面用に公開 MCP の設定変更は不要です。
- ブラウザーは共有中に約150ミリ秒間隔で表示内容を比較します。通常は手元で縮小した画像または表示中の行を比較し、変化したら古い注釈を消します。ブラウザー内の描画はゲスト側の画像にも他の閲覧者の画面にも入りません。注釈は最長25秒で消えます。
- 依頼時、処理中の画面変化、操作後、Hermes が再確認するときに、長辺最大1,440ピクセルの JPEG または表示行、指示、端末名、直近の会話を設定済みの推論先へ送ります。画像対応モデルを使ってください。動画を常時送る方式と異なり、待機中の画像は送りません。小さな変化や低コントラストの差は検出できない場合があります。
- 入力直前に接続先、座標系、画面の差分を再確認します。画面専用の非公開 MCP は `screen_view`、`screen_mark`、`screen_input` だけを提供します。1操作ごとに表示の更新を待ち、最新の画像と変化の有無を返します。前の画像用の識別子は失効します。依頼中にさらに画面が変わった場合は最大2回見直し、すでに入力を送っていた場合は読み取り専用にします。動き続ける画面では途中で停止することがあります。
- マイク音声は WebRTC で OpenAI の GPT Live に送信します。画面共有では認識テキストだけを Hermes に渡します。回答はブラウザーの重ね表示に返し、通話への読み上げ依頼は出しません。線、円、枠、矢印、ポインター、短文の表示が可能です。
- 発話途中の開始は、日本語と英語の一部の明確な質問、位置の指定、ボタン操作、キー操作が対象です。該当する部分の認識後、約220ミリ秒待って否定や条件が続いていないか確認します。その他は約1.5秒の認識の切れ目を待ちます。追加の指示は先行操作に続けて処理します。音声認識とモデルの応答時間は別途かかります。
- 同じブラウザーの画面共有どうしで直近の会話を共有します。Web アプリからも `windows_console_context` を通じて参照できます。公式 Web アプリの履歴は別管理です。画面共有の停止は、公式 Web アプリやほかの MCP クライアントから依頼した作業には適用されません。
- 更新後は、利用中の接続を終了できるタイミングで `systemctl --user restart windows-html-console.service` を実行してからコンソールを再読み込みします。初期設定と音声設定は[通話の設定](#コンソールから通話する)を参照してください。

### 画面共有の動作確認

操作を許可する前に、ポインターを表示するだけの依頼で位置を確認します。テスト用画面で操作を許可し、クリック後に変化した内容を確認します。複数手順の途中で **Esc** を押し、許可が外れ、後続入力が届かないことを確認します。Chrome タブを切り替え、バーと注釈が消えることも確認します。

次のテストは推論 API と通話の相手をローカルで模擬します。後半の2つは Docker とセットアップ済みの Hermes イメージを使います。

```sh
uv run --locked --project console/mcp python -m unittest console.tests.test_hermes_screen
uv run --locked --project console/mcp --with playwright python console/tests/hermes_surface_e2e.py
uv run --locked --project console/mcp --with playwright python console/tests/hermes_freshness_e2e.py
uv run --locked --project console/mcp --with playwright python console/tests/hermes_annotations_e2e.py
uv run --locked --project console/mcp --with playwright python console/tests/hermes_screen_voice_e2e.py
uv run --locked --project console/mcp python -m unittest console.tests.hermes_screen_runner_e2e
uv run --locked --project console/mcp --with playwright python console/tests/hermes_screen_e2e.py
```

日本語版 Windows 11 ISO、KVM、Windows Console 用 Docker イメージ、Chrome がある環境では、次のテストで一時 VM のセットアップ画面を操作します。初回の言語選択画面を前提にしています。音声の文字起こしイベントとモデル判断は模擬し、Windows の画面、キー、マウス、停止時の解放、倍率変更を実際の接続で確認します。テスト後にこの VM だけを削除します。

```sh
uv run --locked --project console/mcp --with playwright python console/tests/hermes_windows_screen_e2e.py
```

## Hermes とチャットする

Web コンソールの起動時に、直近に使ったブラウザーのプロファイルで Hermes 本体がバックグラウンド起動します。初めての利用時は、コンソールへのアクセス時にプロファイルを作成します。Hermes が停止した場合は、Web コンソールが15秒ごとに状態を確認し、自動で再起動します。

VM 管理画面と Windows、Android、Chrome、Linux の各コンソールでは、ページの読み込み時に公式 Hermes Web アプリを非表示のまま準備します。この段階では端末を切り替えず、マイクも使いません。Hermes にマウスを重ねると小窓が表示されます。クリックやタップで小窓を固定し、そのままチャットや音声通話ができます。アイコンはドラッグして移動できます。

- 小窓上部の四隅のアイコンで表示を拡大できます。下向きの矢印で最小化しても下書きは残り、通話も続きます。通話を終えるときは、アプリ内の終話ボタンを押してください。
- 同じブラウザーで同じコンソールのアドレスを使うと、各画面から同じプロファイルの会話を開けます。目的の会話が表示されないときは Web アプリの履歴から選びます。
- 「この画面」は、最後に Hermes を開いたコンソールです。Hermes は `windows_console_context` で、起動時の端末名と ID、Chrome の選択タブや Linux の tmux セッション、コンソールでの VM 作成結果などを参照できます。対象を切り替えるときは、使いたい画面から Hermes を開き直してください。
- VM 作成時は、返された確認リンクを同じブラウザーで開き、設定を確認してから **VM を作成** を押します。

チャットには `./console/hermes/setup.sh` で設定する推論プロバイダーと、[公開 MCP の HTTPS SSE サービス](../console/README.md#lan-から-sse-で接続する)が必要です。入力内容、直近のやり取り、ツールが参照した画面や端末名、ログなどが推論先に渡ります。パスワードや API キーは入力しないでください。

## Hermes Web アプリを開く

別タブで開くときは、小窓上部の **Hermes Web アプリ ↗**、管理画面の **Hermes Web アプリ**、または `/hermes/` の起動ボタンを使います。初回やサービスの再起動直後は、バックグラウンドでの準備に数十秒かかる場合があります。サインインリンクは一度だけ有効です。サービスの再起動後はコンソールから開き直します。

- コンソール内蔵のリバースプロキシが、管理画面と同じポート（既定は `6083`）で HTTP、ストリーミング、WebSocket を受け付けます。Web アプリにはプロファイルごとに `hermes-<識別子>.localhost` を割り当て、管理画面とブラウザー上の権限を分けます。追加の待受ポートや nginx の設定は不要です。
- 公式アプリのセッション、ファイル、設定はブラウザーのプロファイルごとに `state-console/hermes/webapp/` 配下に保存します。コンソールのサイトデータを消すと別のプロファイルとして起動します。
- 端末・ファイル操作の対象は専用コンテナです。ホストのファイルシステムや Docker ソケットには直接アクセスできません。推論、通話の開始、公開 MCP はホスト経由で利用します。コンテナからの直接のインターネット接続が必要な外部連携には制限があります。

## コンソールから通話する

管理画面の **Hermes と通話** または各コンソールの Hermes から小窓を開き、**Talk to Hermes** を押してマイクを許可します。ホストが直近の会話と接続情報を OpenAI に送り、ブラウザーが WebRTC で音声を送受信します。GPT Live から調査や操作を頼まれた Hermes は、同じ会話のモデルとツールを使って結果を返します。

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

ホストは公開先の証明書を検証し、Web アプリのプロファイルごとに認証済み MCP 接続を維持します。接続できない場合はチャットや通話を開始できません。MCP の認証トークンはホストに保持します。Hermes は Web アプリの起動時に専用コンテナで [windows-console スキル](../console/hermes/skills/windows-console/SKILL.md) を読み込み、公開 MCP の全ツールを利用できます。対象の指定やゲスト操作については公開 MCP と同じ権限があるため、操作する端末を明示してください。

マイクの音声は OpenAI に送信されます。[GPT Live のクライアント委譲](https://developers.openai.com/api/docs/guides/live-delegation)が発生すると、直近の発話、共有されたチャットと通話のやり取り、作成案、スキル本文、参照した画面やログなどのツール結果が Hermes の推論先に送信されることがあります。OpenRouter の `openai/gpt-6.2-sol` では推論が必須のため、音声からの依頼や会話タイトル作成時の `reasoning_effort` が `none` なら `low` で送信します。

### チャットや通話で画面を確認する

「Windows 11 の画面を見て、今どこで止まっているか教えて」と端末名を添えて依頼します。画面を読むのは Hermes の推論モデルです。GPT Live は確認結果を音声で伝えます。コンテナ内ではモデルの画像対応を自動判定できないことがあるため、`openai/gpt-6.2-sol` と `gpt-6.2-sol` には画像入力を明示的に有効にしています。

単発の `console_screen` は PNG を返します。[画面ストリーム](../console/README.md#mcp-の画面ストリームと連続操作)では、`console_stream_open` で得た `stream_id` を同じ接続の `console_stream_next` に渡し、初回は `after=0` で JPEG を取得します。更新を待つときは直前のフレーム番号を渡し、終了時に `console_stream_close` を呼びます。フレームの URI やコンテナ内のファイルパスだけでは推論先から画像を参照できません。

### チャットや通話から Windows VM を作る

1. Windows のインストール ISO とテンプレートを管理画面で登録します。
2. 「Windows マシンを作って。ユーザー名は L U N A、パスワードなし」と依頼します。VM 名、テンプレート、ローカルユーザー名を作成案で確認し、必要に応じて変更します。パスワードは伝えないでください。
3. ネットワークの設定を確認し、**VM を作成** を押すと、管理画面の確認用 MCP 接続を通じて停止状態の VM が登録されます。既定では外部ネットワークに接続しません。**見送る** で未確定の案を閉じます。確認画面は会話内のリンクから開きます。外部クライアントから直接 `vm_create` を呼ぶとすぐに登録されます。
4. VM 一覧の **起動して開く** から Windows のインストールを進めます。ユーザー名を指定した場合、初回セットアップ用の[応答ファイル](https://learn.microsoft.com/windows-hardware/customize/desktop/unattend/microsoft-windows-shell-setup-useraccounts-localaccounts-localaccount)にパスワードなしのローカル管理者を設定します。自動サインインは設定しません。ユーザー名を空欄にした場合は通常のセットアップを行います。

補助 CD の `Autounattend.xml` は、[Windows セットアップによる検出](https://learn.microsoft.com/windows-hardware/manufacture/desktop/windows-setup-automation-overview)のために Windows PE の既定のファイアウォール設定を明示します。インストール先のディスクやエディションは自動選択しません。ローカルユーザーを指定した場合は、初回設定の[ネットワーク接続画面](https://learn.microsoft.com/windows-hardware/customize/desktop/unattend/microsoft-windows-shell-setup-oobe-hidewirelesssetupinoobe)とオンラインアカウント画面を省略します。初回サインイン時にパスワード変更画面が出た場合、パスワードなしで使うには各欄を空のまま確定します。

## 公開 MCP から Hermes のスキルを改善する

認証済み SSE または stdio のクライアントから、`hermes_run`、チャット、GPT Live から Hermes に委譲された依頼で共通のスキルに操作手順を追加できます。モデルの重みは変更しません。ツール一覧が古い場合は再接続します。

| 順序 | MCP ツール | 渡す引数の例 |
| --- | --- | --- |
| 1. スキル本文と現在の版を確認 | `hermes_inspect` | `{}` |
| 2. 現在の動作を評価 | `hermes_evaluate` | `{"prompt":"Android の起動失敗を調べて","expected_tool":"container_logs"}` |
| 3. 改善案を保存せずに評価 | `hermes_evaluate` | `{"prompt":"Android の起動失敗を調べて","expected_tool":"container_logs","guidance":"Android 起動失敗時は再起動前に container_logs を確認する。"}` |
| 4. 確認した手順を追加 | `hermes_train` | `{"guidance":"Android 起動失敗時は再起動前に container_logs を確認する。","expected_revision":"手順1のrevision"}` |
| 5. 反映結果を確認 | `hermes_inspect` と `hermes_evaluate` | 手順 1 と 2 を繰り返す |
| 6. 必要に応じて直前の版に戻す | `hermes_rollback` | `{"expected_revision":"手順5のrevision"}` |

評価では設定済みの推論モデルを使用するため、利用料金が発生する場合があります。指定した発話をそのまま独立した Hermes CLI に渡し、Web アプリと同じコンソール用ツール定義で操作を模擬します。Windows VM と Chrome・Linux・Android コンテナは架空です。`windows_console_context` は架空の Android 端末と空の会話履歴を、`vm_create` は模擬の確認リンクを返します。

返答は `answer`、選んだツールと引数の項目名は `actions` に入ります。`passed` は指定したツールをスキーマに合う引数で 1 回以上呼んだかどうかを示します。`expected_tool` を省くと `passed` は `null` です。

特定の値も判定するには `expected_arguments` を指定します。たとえば、次の引数で `hermes_evaluate` を呼ぶと、通話と同じ処理で整えた作成案のユーザー名が `LUNA` か確認できます。期待値は推論への指示に含めません。指定していない引数や操作順、返答の妥当性は別途確認してください。

```json
{
  "prompt": "Windows マシンを新しく作って。ユーザー名はルナ、L U N A、パスワードなし。",
  "expected_tool": "vm_create",
  "expected_arguments": {"username": "LUNA"}
}
```

Web アプリは Hermes 標準の `skills.auto_load` で `windows-console` を読み込みます。手順を追加または復元すると、同じホストの同じ設定ディレクトリを使う常駐プロファイルで `hermes sessions refresh-prompts` を実行します。進行中の処理と会話履歴はそのままで、次のターンから変更が反映されます。停止中のプロファイルは次回起動時に読み直します。

更新が競合した場合は `hermes_inspect` で最新の版を確認してください。`refresh_pending: true` が返った場合、変更は保存済みですが、一部のプロファイルで再読み込みを確認できていません。同じ操作を繰り返すと手順が重複したり、さらに一つ前の版に戻ったりします。Docker の状態を確認し、通話などの終了後に `systemctl --user restart windows-html-console.service` を実行してください。

追加手順の合計は UTF-8 で 8,192 バイトまでです。履歴は既定で `state-console/hermes/voice-training.json` に保存し、現在の `SKILL.md` だけを Web アプリに読み取り専用で共有します。通話履歴は自動で学習に使いません。秘密情報や会話の全文は手順に含めないでください。

## AgentMail でメールを送受信する

`windows-console` の接続先と認証トークンはそのまま使います。ホストに設定した受信箱を、同じ MCP を利用できる全クライアントと Hermes Web アプリで共有します。メール専用の受信箱を推奨します。メールを AI に読ませると、件名や本文などがそのクライアントの推論プロバイダーに送られることがあります。

1. [AgentMail Console](https://console.agentmail.to) で使用する受信箱のアドレスを確認します。Settings → API Keys で受信箱に限定したキーを作成します。[権限](https://docs.agentmail.to/permissions) は一覧・本文取得に `message_read`、送信・返信に `message_send` が必要です。
2. Windows Console ホストのプロジェクト直下で次のコマンドを実行します。受信箱のメールアドレスと専用 API キーを順番に入力します。キーは非表示です。チャットや MCP の引数には入力しないでください。

   ```sh
   ./console/hermes/setup.sh --agentmail mail
   ```

3. 設定時は一覧を 1 件だけ取得してアクセスを確認します。テストメールは送信しません。成功した場合だけ、既定では `state-console/hermes/agentmail-mail.json` に権限 `0600` で保存します。キーの更新も同じコマンドで行います。`mail` を実行すると閲覧対象は指定した受信箱 1 件に戻ります。次のツール呼び出しから反映されます。
4. MCP クライアントで `agentmail_status` を呼び、`configured` と送信元を確認します。次に `agentmail_list_messages` を `{"limit": 1}` で呼ぶと API への接続を確認できます。ツールが表示されない場合は MCP を再接続してください。

| ツール | 使い方 |
| --- | --- |
| `agentmail_status` | 送信元の `inbox_id` と閲覧できる全アドレスの `inbox_ids` を確認します。外部 API には接続しません。 |
| `agentmail_list_all_messages` | 全受信箱から新着順にまとめて取得します。各受信箱から取得する件数は `limit_per_inbox` で指定します。既定は 20 件、範囲は 1〜100 件です。 |
| `agentmail_list_messages` | `inbox_id` で指定した受信箱を確認します。省略時は送信元の受信箱が対象です。既定は 20 件で、`limit` は 1〜100 です。`labels` に `["unread"]` や `["sent"]` を指定できます。 |
| `agentmail_get_message` | 一覧の `inbox_id` と `message_id` を山括弧も含めてそのまま指定し、本文を取得します。 |
| `agentmail_send_message` | `to` にアドレスの配列、`subject` に件名、`text` に本文を指定して実際に送信します。 |
| `agentmail_reply_to_message` | 元のメールの差出人と返信先を確認し、`message_id` と `text` を指定して実際に返信します。 |

送信・返信の成功時は `message_id` と `thread_id` が返ります。送信ごとに一意の `idempotency_key` を指定すると、[同じ内容を同じキーで再試行した際の二重送信を防げます](https://docs.agentmail.to/idempotency)。有効期間は送信完了後 24 時間です。応答が途切れた場合は、先に送信済みメールを確認してください。

### 複数の受信箱をまとめて確認する

保存済みのキーで[受信箱一覧](https://docs.agentmail.to/api-reference/inboxes/list)を取得でき、各受信箱のメールを読める場合、ホストで次を実行します。対象はその時点でキーから見えるすべての受信箱です。これらのメールは同じ MCP のクライアントからも読めるようになります。

```sh
./console/hermes/setup.sh --agentmail sync-inboxes
```

全受信箱を確認できた場合だけ閲覧対象を更新します。追加分は閲覧専用です。送信元は変わりません。受信箱を追加・削除した後やキーの再設定後は、再度同期してください。

Hermes に「すべての受信箱の未読メールを確認して」と伝えるか、`agentmail_list_all_messages` を `{"labels": ["unread"]}` で呼び出します。同じメールが複数の受信箱に届いた場合は受信箱ごとに表示します。結果の `inboxes` にある個別の `error` と `next_page_token` を確認してください。続きは `agentmail_list_messages` に、その受信箱の `inbox_id`、`page_token` と同じ絞り込み条件を渡します。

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

Chrome とテスト用の起動先で、アイコンの移動、同一ポートでの起動、端末情報の引き継ぎとキーボード操作を確認できます。

```sh
uv run --locked --project console/mcp --with playwright python console/tests/hermes_chat_e2e.py
uv run --locked --project console/mcp --with playwright python console/tests/hermes_endpoints_e2e.py
uv run --locked --project console/mcp --with playwright python console/tests/hermes_webapp_ui_e2e.py
```

公式 Web アプリ、テスト用の認証付き HTTPS MCP、Chrome の模擬マイクとローカルの WebRTC 接続で、チャット、VM 作成の承認、音声からのコンテキスト参照を確認できます。音声と推論の API はどちらもローカルで模擬するため、実際のキーは不要です。事前に `./console/hermes/setup.sh --update-image` でイメージを取得してください。

```sh
uv run --locked --project console/mcp --with playwright python console/tests/hermes_webapp_e2e.py
```
