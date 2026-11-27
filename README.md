# disport

Windows・macOS向けのCLI/TUIです。端末への接続、画面共有、画面選択、画質設定をターミナルから操作し、映像表示にはMoonlight/SDLを使います。Sunshine互換ホストと受信部品は専用フォルダーで管理します

旧独立試作の名称をdisportへ変更しました。既存DeskPortのGUIアプリとは独立しています

## 導入

Python 3.10以降と[uv](https://docs.astral.sh/uv/getting-started/installation/)が必要です。GitHubの[Release](https://github.com/snchngny/disport/releases/latest)から`disport-<version>.zip`を展開し、フォルダー内で実行します

```sh
uv sync --frozen --no-dev
sh ./disport
```

Windowsでは `disport.ps1` または `start.cmd`、Macでは `disport.command` のダブルクリックでもTUIを起動できます

ソースを変更する場合は `git clone https://github.com/snchngny/disport.git` → `uv sync --frozen` を使います。Git checkoutの更新はGitで行い、配布版の自己更新とは分けます

## TUIの操作

↑↓・Enterで選択し、Escで戻ります。よく使う操作を6入口にまとめています

`c`で接続、`d`で切断、`m`でMac作業フォルダー、`u`で更新確認を開けます。`Ctrl+P`では操作名を入力して検索できます

| 入口 | 操作 |
| --- | --- |
| 相手へ接続 | 接続先・画質を選択して受信、接続の切断 |
| 画面共有 | 共有開始・停止、共有する画面、申請の確認・承認 |
| Macで作業 | 選択フォルダーでCodexを開く、Mac作業エージェント |
| 接続先 | 接続先の登録、ペアリング、端末一覧 |
| 設定・診断 | 画質、OS権限、診断、ログ |
| 更新 | 最新版の確認と適用 |

映像受信はMoonlightの別ウィンドウで表示します。切断はTUIまたは `disport disconnect`、TUI自体の終了は `q` です。TUI終了と共有停止は別の操作です

## 映像・共有部品

部品やログ、ペアリング情報は `.local/`、Python依存は `.venv/` に保存します。初回に固定SHA-256を確認する準備スクリプトで用意します。配布物にはOS別のネイティブバイナリを同梱しません

- Windows x64：`uv run python scripts/prepare-runtime.py --help`
- Intel Mac：`uv run python scripts/prepare-macos-runtime.py --help`
- 遠隔実行のDistant部品：`uv run python scripts/prepare-agent-runtime.py --help`

映像ホストの準備には[Sunshine互換ホストの公開ソース・配布物](https://github.com/snchngny/deskport/releases)から取得した展開済み部品が必要です。各スクリプトの引数へ渡してください。Moonlight側は公式配布物を取得します。Intel Big Sur向けの受信部品はMoonlight 6.1を使用します。Apple Silicon用の映像部品の準備手順は現時点では含みません

画面収録・入力許可はTUIの「設定・診断 → 権限」からOS設定を開いて本人が許可します。共有の管理画面はループバック、UPnPは無効です。画面共有の承認とコマンド実行の承認・鍵は別です

## CLI

```sh
sh ./disport --help
sh ./disport doctor
sh ./disport targets add desktop 192.0.2.20
sh ./disport pair desktop
sh ./disport connect desktop
sh ./disport disconnect
sh ./disport displays list
sh ./disport sharing start
sh ./disport sharing stop
```

例のIPは説明用です。自分の接続先を指定してください。`--json`で機械可読の結果を返します。接続先識別・探索にはMoonlightのホスト識別子とLAN探索を使い、保存IPだけで同一端末と判断しません

## MacのフォルダーでCodexを使う

この機能は、別途用意したWindows側CLIサーバーのCodexを使い、Mac上のファイルとシェルを操作します。公式Codex exec-serverとDistant/psmuxの端末接続を使用します。別のWindows用CLIを自動でMac実行に変える機能ではありません

公開接続設定は `.local/standalone/cli-hosts/<name>.json`、認証はOSの資格情報ストアへ保存します。接続設定にはWindows側のCLIサーバーとworkspace起動スクリプトが必要です。このrepoはサーバー全体の管理機能を含みません

設定済みのMacでは次で実行できます

```sh
sh ./disport workspace install-shell
# 新しいターミナルで
cd ~/Documents/my-project
codex
```

同名の既存Codexがある場合は上書きしません。`disport-codex`を使ってください。TUIの「Macで作業」からはフォルダーを指定してTerminalを開けます

実行先が利用できなければエラーにし、Windowsローカルのフォルダーへ切り替えません。Codexの上部表示にはWindows側クライアントの場所が出る場合があります。実際のMac作業場所は `pwd` の実行で確認できます

## 更新

```sh
sh ./disport update check
sh ./disport update apply
```

更新先はこのrepoの最新stable Releaseです。TUIでは確認画面を経て適用します。起動時に自動更新は行いません。更新はソースと依存定義を対象にし、`.local/`の設定・端末情報・実行部品とOS認証ストアを保持します。ネイティブ映像部品の更新は含みません

旧名称の資格情報は既存の鍵を再利用し、端末を新規作成しません。上流の実行ファイル名や環境変数、旧版との互換キーには元の名称が残ります

更新中は新しい操作を開始しないでください。更新後はTUIを終了して起動し直します。失敗時の扱い・保存先は更新結果に表示されます。Git checkoutでは自己更新せずGitで更新します

## 検証・開発

```sh
uv sync --frozen
uv run pytest -q
```

テストは合成データを使います。ネイティブ映像やOS権限は実機での確認が必要です。4Kでの性能は機種・エンコーダー・ネットワークによって変わります

`.local/`・`.venv/`・ログ・実際の端末設定・認証情報を公開しないでください。公開配布はソース・テスト・依存定義・説明・ライセンスだけを収録します

## OSSと設計の参考

[Textualの画面](https://textual.textualize.io/guide/screens/)、[lazygitの操作設計](https://github.com/jesseduffield/lazygit/blob/master/docs/keybindings/Keybindings_en.md)を参考に、接続を手前へ、管理操作を下位メニューへまとめています。更新の依存解決には[uv sync](https://docs.astral.sh/uv/concepts/projects/sync/)を利用します

採用部品とライセンスは[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)、本ソースのライセンスは[LICENSE](LICENSE)を参照してください
