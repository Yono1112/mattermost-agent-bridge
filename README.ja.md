[English](README.md) | 日本語

# mattermost-agent-bridge

[Agent Client Protocol (ACP)](https://agentclientprotocol.com/) に対応した任意のコーディングエージェントと Mattermost を接続する、エージェント非依存のブリッジとセルフホスト Mattermost スタックです。チャンネルでの `@mention`、DM、スレッド返信、ボット投稿への絵文字リアクションをトリガーに、Devin・Claude Code・Codex・Antigravity や任意のカスタム ACP エージェントを操作できます。スレッド単位のセッション永続化、ローリング要約、実行中の割り込み・方針転換（steering）、対話型の権限承認カード、Mattermost 組み込み MCP サーバーを備えています。

## 主な機能

- **柔軟なトリガー**: `@mention`（`BOT_NAME`、デフォルト `agent`）、DM、既存スレッドへの返信、ボット投稿への絵文字リアクションに対応。
- **セッション永続化と並列数制御**: スレッド単位（`SESSION_POLICY=thread`）・チャンネル単位・DM 単位で ACP セッションを管理し、対応エージェントでは `session/load` で復元。同時実行は最大 `MAX_CONCURRENT=3` ターンに制限。
- **文脈注入とローリング要約**: 未配信の直近メッセージを `<context>` にまとめて渡し、ウィンドウから押し出された履歴はローリング `<summary>` に圧縮。長いセッションは自動でロールオーバー。
- **実行中の割り込み・バッチ処理**: 依頼者からのキーワード（「待って」「stop」「!steer」など）や `🛑` リアクションで実行中ターンを中断・方針転換。それ以外の追加投稿には `⏳` を付けて次のターンへまとめて配信。
- **対話型の権限承認・質問カード**: ACP `session/request_permission` を自動承認せず、依頼者本人のみ押せるボタンカードとして表示（リクエスト毎のランダムトークンを `hmac.compare_digest` で検証）。`elicitation/create` の選択ボタンや自由入力にも対応。
- **リアクション・先行返信・進捗表示**: ライフサイクルリアクション（`⏳` / `👀` / `✅` / `⏹` / `⚠️`）、`NO_REPLY` による返信抑止、`post_message` での1行先行返信、長時間のツール実行中に出る一時的な `⚙️` 進捗表示。
- **組み込み `mattermost` MCP サーバー**: リアクション操作、1行先行返信、依頼者とボットの双方が参加するチャンネルに限定した読み取りツール（`read_thread` / `read_channel` / `search_posts` / `get_user`）を提供。
- **自動復旧とプロセス監視**: アイドル時やスリープ復帰時の自動リサイクル、パイプ切断時の再起動・1回リトライ、`run-bridge.sh` による単一インスタンス制御と指数バックオフ再起動。

## 対応エージェント

`AGENT_PRESET`（デフォルト: `devin`）でプリセットを選択できるほか、`AGENT_CONFIG` でカスタム JSON 設定、`AGENT_CMD` でコマンドの上書きが可能です。

| プリセット (`AGENT_PRESET`) | エージェント | 実行コマンド | 前提条件 |
| --- | --- | --- | --- |
| `devin` *(デフォルト)* | Devin | `devin --process-model in-process --permission-mode normal --config {root}/presets/devin-permissions.json acp` | `PATH` に `devin` CLI がありログイン済み |
| `claude` | Claude Code | `npx -y @agentclientprotocol/claude-agent-acp` | `PATH` に Node.js / `npx` があり Claude Code 認証済み |
| `codex` | Codex | `npx -y @agentclientprotocol/codex-acp` | `PATH` に Node.js / `npx` があり Codex CLI 認証済み |
| `antigravity` | Antigravity | `agy acp` | `PATH` に Antigravity CLI（`agy` v1.5.0 以降、Gemini CLI の後継）があり、`agy` または `agy acp --login` でログイン済み |

> ACP ハンドシェイク（`initialize` + `session/new`）は `devin` プリセットと `@agentclientprotocol/claude-agent-acp` で動作確認済みです。カスタム設定や `presets/devin-permissions.json` の詳細は [Configuration](docs/configuration.md) を参照してください。

## クイックスタート

### 前提条件

- Python 3（`venv` 対応）と、`PATH` 上の ACP 対応エージェント CLI / アダプタ
- 既存の Mattermost サーバー、または同梱のセルフホストスタック（`./start.sh`）を使う場合は `./mattermost/` に展開した Mattermost、PostgreSQL（`pg_ctl`、`data/pg` 初期化済み）、必要に応じて `tailscale`

### セットアップと起動

1. **Python 依存パッケージをインストール**:

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

2. **`.env` を作成・編集**（git 管理外。`start.sh` と `run-bridge.sh` が自動で読み込みます）:

```bash
cp .env.example .env
# AGENT_PRESET (devin | claude | codex | antigravity), BOT_NAME, MM_URL, MM_SITEURL などを設定
```

3. **Mattermost を起動**（セルフホスト構成の場合。DB 設定は `secrets/mm.env` に配置）:

```bash
./start.sh start
```

> **外部 Mattermost を使う場合**: Bot Account Creation と User Access Tokens を有効にし、ボタンカードから `127.0.0.1:8066` へコールバックできるよう `AllowedUntrustedInternalConnections` に `127.0.0.1 localhost` を追加してください。

4. **ボットアカウントを初期作成**（べき等。`MM_ADMIN_PASSWORD` または `secrets/admin.pw` の管理者パスワードと対象の `MM_TEAM` / `MM_CHANNEL` が必要。`secrets/bot.token` と `invite-link.txt` を生成します）:

```bash
./venv/bin/python setup.py
```

5. **ブリッジを起動**（スタック全体とバックグラウンド監視をまとめて起動することもできます）:

```bash
./run-bridge.sh
# または: ./start-all.sh
```

6. **ヘルスチェック**:

```bash
curl http://127.0.0.1:8066/health
# ok
```

## 詳細ドキュメント

詳細ドキュメントは `docs/`（英語）にあります。

- [Architecture & Internals](docs/architecture.md) — 全体構成、メッセージ処理フロー、`<context>` とローリング要約、割り込み・バッチ処理、リアクション、権限・質問カード、組み込み MCP サーバー
- [Configuration](docs/configuration.md) — エージェント選択、プリセット一覧、カスタムエージェント JSON、シークレット、環境変数リファレンス
- [Operations](docs/operations.md) — サービス操作（`start.sh` / `start-all.sh` / `run-bridge.sh` / `mmctl.sh`）、ログとランタイムデータ、E2E テスト

## ライセンス

MIT License — Copyright (c) 2026 Yono1112.
