# MCP stream recovery implementation plan

**Goal** — 同じ MCP セッションで Chrome と Android を並行取得し、呼び出し結果を失っても表示と入力を安全に継続できるようにする。

**Architecture** — Python 3.12 の asyncio と既存の FastMCP を使う。セッションごとのストリームを ID で管理し、同じ対象の重複取得を防ぐ。stdio、SSE、Streamable HTTP が同じ実装を使う。

## 仕様と制約

- 対象は VM、Android 端末、Chrome のタブごとに識別する。開始処理を含め 1 セッション 4 本までとする。
- 同じ配信条件で再試行すると元の ID と現在の入力番号を返す。条件の競合時は使用中の ID と復旧方法を知らせる。
- 一覧と一括終了は自セッションのみに作用する。取得失敗、切断、5 分間の未使用で回収する。画面の変化だけで未使用の配信を延命しない。
- ポート、認証方式、既存の画面・入力ツールは維持する。検証に合格してから MCP サービスだけを再起動する。

## Task 1 — ストリームの管理と回収

- [x] `console/tests/test_live.py` と `console/tests/test_streamable_mcp.py` に同時取得、重複、ID 紛失、入力番号、セッション分離、異常・アイドル終了の回帰テストを追加する。
- [x] `console/mcp/.venv/bin/python -m unittest console.tests.test_live console.tests.test_streamable_mcp` で旧実装の失敗を確認する。
- [x] `console/mcp/live.py` の開始、取得、購読、入力、終了を切り替える。`console_stream_list()` は streams、`console_stream_close_all()` は closed と stream_ids を返す。
- [x] `console/README.md` と Hermes の案内に復旧手順を記載し、上記のテストを再実行する。

## Task 2 — 検証と反映

- [x] `uv run --locked --project console/mcp python -m unittest discover -s console/tests` の結果と差分レビューを確認する。
- [x] `systemctl --user restart windows-console-mcp-sse.service` の後にサービス状態、両通信方式のツールと回収動作を確認する。

## レビューの重点

初回フレーム待機中の別対象の開始、部分失敗後の一覧、終了と再試行の競合、購読中の静止画、セッションをまたぐ ID 指定を確認する。
