# OSSの再利用

- OpenAI Codex exec-server 0.172.0：Mac上のファイル・コマンド実行を担当する独立部品。Apache-2.0。公式Intel Macアーカイブとバイナリを固定SHA-256で検証します。https://github.com/openai/codex/tree/rust-v0.172.0/codex-rs/exec-server
- websockets 15.0.1：公式executorのJSON-linesをTLS WebSocketへ接続。BSD-3-Clause。https://github.com/python-websockets/websockets/tree/15.0.1
- `cli_host_transport/`：独立CLIサーバー用の既存クライアント・TLS・端末・manager監督処理を再利用。パッケージ内参照用にimportを変更しています。Windows側と同じDistant標準APIを使用します

- Distant v0.20.0：遠隔コマンド・PTY・ファイル操作の独立実行部品として利用。MIT OR Apache-2.0。Python側にソースをコピーせず、公式バイナリを固定SHA-256で検証して `.local/runtime/agent/` へ配置します
- ソース・ライセンス宣言：https://github.com/chipsenkbeil/distant/blob/v0.20.0/Cargo.toml 。公式バイナリ：https://github.com/chipsenkbeil/distant/releases/tag/v0.20.0

- `src/disport/protocol/pairing.py`：StanfordFSL/moonlight-python commit `39750600171ace8cde931152451ba930ca240c03` の同名ファイルから再利用。GPL-3.0-or-later。元の手順・説明を保持しています
- 元ソース：https://github.com/StanfordFSL/moonlight-python/blob/39750600171ace8cde931152451ba930ca240c03/moonlight_python/pairing.py
- 同OSSのメディア処理・ネイティブ拡張は導入していません。HTTP通信は、このCLIの証明書固定・通信量制限・接続解放を行う実装です
- ライセンス本文はルートの`LICENSE`を参照してください
- Moonlight/SDLとSunshine互換ホストは独立したOSS部品として利用し、配布元のライセンスと通知を部品内に保持します

- `python-zeroconf`：LAN内のmDNSサービス探索に利用。LGPL-2.1-or-later。https://github.com/python-zeroconf/python-zeroconf 。同梱するPythonパッケージにライセンス情報を保持します
