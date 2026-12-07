# decision-inbox

AI エージェントが人に求める判断を、1つのキューに集めるローカルの Web アプリです。
エージェントは HTTP でカードを登録し、人は PC かスマホで選択肢を選びます。
選んでから5秒後に、判断を依頼元のエージェントへ返します。

Python の標準ライブラリだけで動き、カードは SQLite に保存します。
待ち受けるのはループバックアドレスだけです。
UI は日本語です。

## 作った理由

複数のエージェントを並行で動かすと、各エージェントがそれぞれのチャットで止まって質問してきます。
質問が埋もれ、同じ種類の質問に別々の場所で答えることになります。
decision-inbox では、どのエージェントも同じ形式のカードで質問し、人は1つの一覧から順に判断できます。

## 動作環境と前提

T3 Code は必須ではありません。
判断を T3 Code のスレッドへ返すカードにだけ、T3 Code の `t3` CLI が要ります。

| 項目 | 内容 |
|---|---|
| OS | macOS で動作を確かめています。ほかの OS では確かめていません |
| Python | 3.10 以降。標準ライブラリだけで動き、インストールが必要な依存パッケージはありません |
| 待ち受け | `127.0.0.1` だけ。スマホから使うときは、`tailscale serve` などでプライベートネットワークの中にだけ公開します |
| issue hook | 任意。`DECISION_INBOX_ISSUE_HOOK` を設定しなければ、チケットは更新せずに動きます |

判断を返す先（`reply_to.kind`）ごとの前提は次のとおりです。

| `reply_to.kind` | 前提 |
|---|---|
| `t3` | `t3 thread send` を呼ぶので、T3 Code の `t3` CLI が要る。CLI の場所は `T3_BIN` で変えられる |
| `file` | 指定したパスに JSON を書き込むだけなので、T3 Code が無くても動く |
| `tmux` | 登録は受け付けるが、返す処理はまだ作っていない |

## 起動

```sh
python3 serve.py
```

http://127.0.0.1:18780/ を開きます。
`127.0.0.1`、`localhost`、`::1` 以外のアドレスを bind しようとすると、起動時にエラーで止まります。

スマホから使うときは、別のアドレスで bind せずに、プライベートネットワーク内にポートを公開します。
Tailscale なら次のとおりです。

```sh
tailscale serve --bg --https=18780 http://127.0.0.1:18780
```

開くときのホスト名を、スキームとポートを除いて `DECISION_INBOX_ALLOWED_HOSTS` に追加します（例: `my-mac.example.ts.net`）。
受け付けるホスト名は起動時のログに出ます。

| 環境変数 | デフォルト | 意味 |
|---|---|---|
| `HOST` | `127.0.0.1` | bind するアドレス（ループバックのみ） |
| `PORT` | `18780` | bind するポート |
| `DECISION_INBOX_DB` | `~/.local/state/decision-inbox/decision_inbox.sqlite3` | SQLite ファイル |
| `DECISION_INBOX_GRACE_SECONDS` | `5.0` | 判断を送るまでの、取り消しできる時間（秒） |
| `DECISION_INBOX_DELIVERY_MODE` | `live` | `live` は返信を送る。`dry-run`（または `mock`）は `t3` と `tmux` の返信と issue hook を実行しない。`file` の返信は書き込む |
| `DECISION_INBOX_ALLOWED_HOSTS` | 未設定 | ループバックの名前に加えて受け付けるホスト名（カンマ区切り） |
| `DECISION_INBOX_ISSUE_HOOK` | 未設定 | `issue_id` を持つカードについて、返信の後に実行するコマンド |
| `DECISION_INBOX_ISSUE_LABEL` | `Issue` | 紐づくチケットを UI で表示するときの名前 |
| `T3_BIN` | `t3` | `reply_to.kind = "t3"` で使う `t3` CLI |
| `DECISION_INBOX_QUIET` | 未設定 | `1` にするとリクエストログを出さない |

自分用の設定はこのリポジトリに置かず、`serve.py` を起動するサービスマネージャーの環境変数などで渡します。

## セキュリティ

認証はありません。
ポートに到達できる人は誰でも、すべてのカードを読み、判断できます。
プライベートネットワーク内にポートを公開した場合、そのネットワークにいる全員が同じ権限を持ちます。

`Host` ヘッダーがループバックの名前でも `DECISION_INBOX_ALLOWED_HOSTS` の名前でもないリクエストは拒否し、DNS rebinding を防ぎます。
書き込みのリクエストに `Origin` ヘッダーがある場合は、origin が `Host` ヘッダーと一致するときだけ受け付けます。
そのため、他のサイトや別のポートから配信したページはカードを判断できません。
`curl` や CLI など、`Origin` ヘッダーのないリクエストは受け付けます。
スクリプトを実行できるスキーム（`javascript:`、`data:`、`vbscript:`）のリンクは、テキストとして表示します。

`file` の返信は、カードを登録したエージェントが指定したパスにそのまま書き込みます。
すべての利用者とすべてのエージェントを信頼できるマシンとネットワークでだけ動かしてください。

## カードの登録

```sh
curl -X PUT http://127.0.0.1:18780/api/cards/release-date \
  -H 'Content-Type: application/json' \
  -d @card.json
```

```json
{
  "project": "Example App",
  "context": "The weekly release is paused until the login bug fix is merged.",
  "recommendation": "Merge the fix first and resume the release on 2026-12-10.",
  "issues": [
    {
      "question": "When should the weekly release resume?",
      "recommendation": "2026-12-10",
      "sub_issues": ["The fix is verified by 2026-12-09"]
    }
  ],
  "options": [
    {"id": "approve", "label": "As recommended", "effect": "Merge the fix and resume on 2026-12-10"},
    {"id": "hold", "label": "Hold", "effect": "Stop and wait for further instructions"}
  ],
  "deadline": "2026-12-10",
  "priority": "high",
  "sources": [{"label": "Bug report", "url": "https://example.com/issues/42"}],
  "reply_to": {"kind": "t3", "thread_id": "your-thread-id"},
  "created_by": "release-agent"
}
```

| フィールド | 必須 | 意味 |
|---|---|---|
| `project` | はい | プロダクト名またはプロジェクト名 |
| `context` | はい | 何についての判断か。判断する人が知っている言葉で書く |
| `recommendation` | はい | エージェントの結論と理由 |
| `issues[]` | はい | 問い。任意で `recommendation`、`sub_issues[]`、`options[]` を付ける |
| `options[]` | はい | `{id, label, effect}`。`effect` には、その選択肢が選ばれた後にエージェントが何をするかを書く |
| `reply_to` | はい | 判断の送り先。後述 |
| `created_by` | はい | カードを登録したエージェントの名前 |
| `title` | いいえ | 省略すると `context` の最初の1文になる |
| `deadline` | いいえ | `YYYY-MM-DD` |
| `priority` | いいえ | `high` または `normal` |
| `sources[]` | いいえ | URL の文字列、または `{label, url}` |
| `outbound[]` | いいえ | 第三者に送るものを `{channel, to, body}` で書く。判断する人が全文を確認する必要がある |
| `issue_id`, `issue_url` | いいえ | 紐づくチケット。`issue_url` はリンクとして表示し、`issue_id` は issue hook に渡す |

どのカードにも最後の選択肢として `__other__` が付きます。
`__other__` を選ぶときはメモの入力が必須です。
同じキーで `PUT` すると、カードを置き換えて未判断の状態に戻します。
ただし、そのカードに送信待ちの判断がある場合は置き換えません。

## よいカードの書き方

- 1枚のカードで聞く判断は1つにする。問いが2つあるときは、それぞれ単独で答えられるように2枚に分けて登録する。
- 推奨案を先に書き、理由を添える。判断する人がカードだけを読んで答えられるようにする。
- すべての選択肢に `effect` を付け、次に何が起きるかを書く。
- 資料は、判断する人がスマホで開ける URL でリンクする。ローカルのファイルパスは別の端末から開けない。
- 他の人に送るものは宛先と全文を付けて `outbound` に入れる。
- 判断する人本人が決めるべきことだけを聞く。エージェントが自分で決めて取り消せる選択は、キューに入れない。
- 判断ごとに変わらないキーを使い、更新したときにカードが重複せず置き換わるようにする。

## 返信

取り消しできる時間が過ぎると、判断を送ります。
返信の本文は次のとおりです。

```text
[decision-inbox] key=release-date
判断: As recommended（option=approve）
補足: <note, when given>
承認文案ハッシュ: <sha256 of outbound, when present>
```

| `reply_to.kind` | フィールド | 送り方 |
|---|---|---|
| `t3` | `thread_id` | 返信を stdin に渡して `t3 thread send <thread_id> -` を実行する |
| `file` | `path` | 判断を JSON で `path` に書き込む |
| `tmux` | `target` | 登録は受け付けるが、`live` での送信はまだ実装していない。`live` モードではカードがエラーで失敗する |

返信に失敗したカードはエラーの内容とともに `failed` の状態になります。
UI か CLI から再送してください。

### Issue hook

`DECISION_INBOX_ISSUE_HOOK` に実行ファイルを設定すると、返信を送った後に紐づくチケットを更新できます。
hook は `issue_id` を持つカードについてだけ、`<hook> <issue_id>` の形で実行します。
終了コードが0以外のとき、カードは `failed` になります。
再送すると hook だけを再実行するので、エージェントが同じ返信を2回受け取ることはありません。
hook を設定しない場合、紐づくチケットは UI に表示するだけで、変更しません。
hook を設定すると、`GET /api/health` が `issue_hook: true` を返し、起動時のログに hook のパスが出ます。

## API と CLI

| 操作 | HTTP | CLI |
|---|---|---|
| 作成・置き換え | `PUT /api/cards/{key}` | `bin/decision-inbox put card.json --key <key>` |
| 一覧 | `GET /api/cards?state=open,decided,failed` | `bin/decision-inbox ls` |
| 詳細 | `GET /api/cards/{key}` | `bin/decision-inbox show <key>` |
| 判断 | `POST /api/cards/{key}/decide` | （UI から行う） |
| 取り消し（取り消しできる時間内） | `POST /api/cards/{key}/undo` | |
| 失敗した返信の再送 | `POST /api/cards/{key}/retry` | `bin/decision-inbox retry <key>` |
| 取り下げ | `POST /api/cards/{key}/withdraw` | `bin/decision-inbox withdraw <key>` |
| 削除 | `DELETE /api/cards/{key}` | |
| ヘルスチェック | `GET /api/health` | |

CLI はサーバーのアドレスを `DECISION_INBOX_URL` または `--url` から読みます。

## テスト

```sh
python3 -m unittest discover -s tests -v
```

## ライセンス

MIT
