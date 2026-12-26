# agent-desk

AI エージェントに仕事を任せるときに、人が読むものを「会話担当（front）との会話」と「判断ボード」の2つに絞るための道具です。
次の2つでできています。

| 部分 | 中身 | 起動 |
|---|---|---|
| 判断ボード（旧 decision-inbox） | エージェントが人に求める判断をカードで集める Web アプリ | `python3 serve.py`、CLI は `bin/decision-inbox` |
| desk | front・orchestrator・worker の連絡を SQLite の events で受け渡す CLI と hooks | `bin/agent-desk` |

## 判断ボード

AI エージェントが人に求める判断を、1つのキューに集めるローカルの Web アプリです。
エージェントは HTTP でカードを登録し、人は PC かスマホで選択肢を選びます。
選んでから5秒後に、判断を依頼元のエージェントへ返します。
人の判断を待たない作業（エージェント自身の作業、外部の返事待ち）も、同じカードで並べて経過時間を見られます。

Python の標準ライブラリだけで動き、カードは SQLite に保存します。
待ち受けるのはループバックアドレスだけです。
UI は日本語です。

画面の上のタブは「カード」と「ゴール」の2つです。その下で状態を選びます。

| タブ | 状態（最初の1つが既定） |
|---|---|
| カード | 判断待ち、進行中、完了・済 |
| ゴール | 進行中、完了・取消 |

画面は開いたままでも自動で新しくなります。間隔は、判断待ちと進行中が5秒、完了したものと絞り込み中が30秒です。

一覧の上の検索欄とプロジェクトの選択で、カードとゴールを絞り込めます。2つは一緒に使えます。

- 一覧に出るのは、選んでいるタブと状態に当てはまるものだけです。タブと状態には当てはまる件数が出て、切り替えても条件は残ります。
- 選んでいる状態が空のときは、当てはまるものがある所へ移るボタンが出ます。
- カードは題・案件名・番号・本文、ゴールはタイトル・説明・番号で当たります。空白で区切った語は、すべて含むものだけを出します。
- `#12` は番号が一致するものだけを探します。`12` は本文に含むものも探し、番号が一致したものを先に並べます。別のタブにあれば、そのタブへ移るボタンが出ます。

プロジェクトは、desk（後述）の記録から次の順に決めます。カードの `project` は自由に書く文字なので使いません。

1. カードの返送先が、プロジェクト別オーケストレーターのスレッドなら、そのプロジェクト
2. カードを紐付けたゴールに担当のプロジェクトがあれば、そのプロジェクト
3. 返送先か、ゴールの返送先が orchestrator（引き継ぐ前のスレッドを含む）なら「振り分け役」
4. どれでもなければ「その他」

ゴールは、担当のプロジェクト、返送先の順に同じ決め方をします。
プロジェクト別オーケストレーターのスレッドを付け替えると、前のスレッドへ返したカードは 1 では決まりません。
desk を使っていなければ、プロジェクトの選択は出ません。

### 作った理由

複数のエージェントを並行で動かすと、各エージェントがそれぞれのチャットで止まって質問してきます。
質問が埋もれ、同じ種類の質問に別々の場所で答えることになります。
decision-inbox では、どのエージェントも同じ形式のカードで質問し、人は1つの一覧から順に判断できます。

### 動作環境と前提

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

### 起動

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
| `AGENT_DESK_DB` | `~/.local/state/agent-desk/desk.sqlite3` | プロジェクトを決めるために読む desk の SQLite ファイル。読むだけで書き込まない |
| `AGENT_DESK_T3_STATE_DB` | `~/.t3/userdata/statev2.sqlite` | ゴールの工程に付けた予約の状態を読む、T3 Code の SQLite ファイル。読むだけで書き込まない |
| `T3_BIN` | `t3` | `reply_to.kind = "t3"` で使う `t3` CLI |
| `DECISION_INBOX_QUIET` | 未設定 | `1` にするとリクエストログを出さない |

サーバーの起動中は、最新の書き込みが `-wal` ファイルにだけあることがあります。
バックアップは `sqlite3 <DB> ".backup <保存先>"` で取ります。
復元するときは、サーバーを止め、古い DB と一緒に `-wal` と `-shm` も退避してから差し替えます。

自分用の設定はこのリポジトリに置かず、`serve.py` を起動するサービスマネージャーの環境変数などで渡します。

### セキュリティ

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

### カードの登録

```sh
curl -X PUT http://127.0.0.1:18780/api/cards/release-date \
  -H 'Content-Type: application/json' \
  -d @card.json
```

```json
{
  "project": "サンプルアプリ",
  "context": "ログインの不具合の修正がマージされるまで、週次リリースを止めている。",
  "recommendation": "先に修正をマージし、2026-12-10 にリリースを再開する。",
  "issues": [
    {
      "question": "週次リリースをいつ再開するか？",
      "recommendation": "2026-12-10",
      "sub_issues": ["2026-12-09 までに修正を確かめ終える"]
    }
  ],
  "options": [
    {"id": "approve", "label": "推奨どおり", "effect": "修正をマージし、2026-12-10 に再開する"},
    {"id": "hold", "label": "保留", "effect": "止めたまま、次の指示を待つ"}
  ],
  "deadline": "2026-12-10",
  "priority": "high",
  "sources": [{"label": "不具合の報告", "url": "https://example.com/issues/42"}],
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
| `sources[]` | いいえ | URL の文字列、または `{label, url}`。`https://` か `http://` で始まる URL だけを受け付ける |
| `outbound[]` | いいえ | 第三者に送るものを `{channel, to, body}` で書く。判断する人が全文を確認する必要がある |
| `issue_id`, `issue_url` | いいえ | 紐づくチケット。`issue_url` はリンクとして表示し、`issue_id` は issue hook に渡す |
| `owner` | いいえ | 誰が次に動くか。`human`（人の判断待ち、既定）、`agent`（エージェントの作業中）、`external`（外部の返事待ち） |
| `next_action` | `owner` が `agent` か `external` のとき | 次の一手。空なら 400 を返す |
| `waiting_on` | `owner` が `external` のとき | 誰の返事を待っているか |
| `media[]` | いいえ | 画像・動画。ローカルのファイルの絶対パスの文字列、または `{path, caption}`。後述 |

どのカードにも最後の選択肢として `__other__` が付きます。
`__other__` を選ぶときはメモの入力が必須です。
同じキーで `PUT` すると、カードを置き換えて未判断の状態に戻します。
ただし、そのカードに送信待ちの判断がある場合は置き換えません。
判断する人が `outbound` の本文を編集していたら、置き換えた後もその編集は残ります（「外部送信案の編集」を参照）。

#### 外部送信案の編集

判断待ちのカードでは、判断する人が「編集」から `outbound` の本文を1件ずつ書き直せます。宛先（`channel`・`to`）は変えられません。
保存すると、カードの `outbound` は編集後の本文になり、`outbound_hash` も編集後の本文から計算し直します。
そのため、確認の画面・ハッシュの照合・返信のどれも、編集後の全文を使います。

編集した後に担当が同じキーで登録し直すと、宛先（`channel` と `to`）が同じ送信案に編集を引き継ぎます。

| 担当が登録し直した本文 | カードの本文 | 判断 |
|---|---|---|
| 編集前の本文、または編集後の本文と同じ | 編集後の本文のまま | できる |
| どちらとも違う | 担当の新しい本文。判断する人の文面も並べて出す | どちらを使うか選ぶまで、どの選択肢でも 400 を返す |
| その宛先の送信案が無い（宛先の書き方を変えたときも含む） | 判断する人の文面を別に出す | その文面を破棄するまで 400 を返す |

カードに答えた後に登録し直したときも、編集を同じように引き継ぎます。

編集の画面を開いている間に、担当が違う本文で登録し直したときは、保存を 409 で断ります。
画面は書きかけの文面を残したまま、担当の新しい文面を並べて出します。

API は `outbound_edits[]` に編集の記録を返します。
項目は、`index`（`outbound` の何件目か。0から数える）・`channel`・`to`・`body`（判断する人の文面）・`draft_body`（担当が登録した本文）・`base_body`（編集する前の本文）・`edited_at`・`status` です。
`status` は `applied`（使っている）・`superseded`（担当の新しい本文と食い違っている）・`removed`（送信案が無くなった）のどれかです。

#### 画像と動画

判断に画面を見る必要があるときは、`media` にローカルの画像・動画のファイルを指定します。

```json
"media": [
  {"path": "/tmp/after.png", "caption": "変更後の画面"},
  "/tmp/operation.mp4"
]
```

- サーバーは登録のときにファイルを読み、DB と同じフォルダの `media/` に内容のハッシュの名前で複製します。元のファイルを後で消しても、カードには残ります。
- 受け付けるのは PNG・JPEG・GIF・WebP の画像と、MP4・MOV・WebM の動画です。形式はファイルの先頭のバイト列で判定し、拡張子は見ません。SVG は受け付けません。
- `path` を使えるのは、`Host` がループバックの名前（`127.0.0.1` など）の登録だけです。`tailscale serve` などプライベートネットワーク経由の登録は、Mac のファイルを読ませないため 400 を返します。登録済みのファイルを `id` で指定するのはどこからでもできます。
- 1件200MB、1枚10件までです。iPhone で再生するなら、動画は H.264 の MP4 にします。
- 画面では「推奨」の下に表示します。動画は Range リクエストに答えるので、iPhone の Safari でも再生できます。
- ファイルは `GET /media/<ハッシュ>.<拡張子>` で配信します。カードの API と同じく `Host` ヘッダーを確かめ、外部のストレージには上げません。
- どのカードからも使われなくなったファイルは、カードの置き換えと削除のときに消します。
- 文面だけを直すときは、`GET` で返った `media[].id` を `{"id": ..., "caption": ...}` で渡すと、同じファイルを使い続けます。
- `bin/decision-inbox put` は相対パスを、CLI を実行したディレクトリからの絶対パスに直して送ります。HTTP で直接登録するときは絶対パスを書きます。

API は各ファイルについて次の値を返します。
`id`・`kind`（`image` か `video`）・`mime`・`name`・`size`・`caption`・`url`（ボードからの相対 URL）・`path`（複製したファイルの絶対パス）。

#### 作業カード

`owner` が `agent` か `external` のカードは、人の判断ではなく作業を記録します。
`options` と `issues` は省略でき、判断はできません（`decide` は 409 を返します）。
作業が終わったら、登録したエージェントが `withdraw` で閉じます。
画面では「カード」の「進行中」に並び、閉じると「完了・済」に移ります。

```json
{
  "project": "サンプルアプリ",
  "title": "見積もりの回答待ち",
  "context": "外部ベンダーに見積もりを依頼した。",
  "recommendation": "回答が来たら3社を比較する。",
  "owner": "external",
  "waiting_on": "架空商事",
  "next_action": "見積もりの回答を受け取ったら比較表を作る",
  "reply_to": {"kind": "t3", "thread_id": "your-thread-id"},
  "created_by": "release-agent"
}
```

#### 最後の動き

API は各カードの `last_activity_at` を返します。
値はサーバーが時計から入れ、リクエストで渡した値は無視します。
カードの作成時、`owner`・`next_action`・`waiting_on` の変更時、状態の変化（判断、取り消し、返送、失敗、再送、取り下げ、再登録）のときに更新します。
`context` などの文面だけを直した `PUT` では更新しません。
画面の経過時間は、閲覧した時刻と `last_activity_at` の差です。
この機能より前に作ったカードは、起動時に `owner = human`、`last_activity_at = updated_at` として扱います。

#### 固定 ID と固有 URL

カード（判断待ち・進行中・完了・済）とゴールには、作成順に1から振られる共通の通し番号（`number`、表示は `#1`, `#2`, ...）が付きます。
同じキーのカードやゴールを更新しても番号は変わらず、削除しても再利用しません。
既存のデータベースを開いたときは、起動時に既存レコードへ作成順で番号を振ります（内容・回答・状態・並び順は変えません）。

判断ボードでカードまたはゴールを選ぶと、URL が `/items/<number>` に変わります。
この URL を直接開くと、対象のタブと状態へ自動で切り替えてその対象を表示します。

### よいカードの書き方

- 同じ案件で同時に聞ける判断は、1枚のカードにまとめる。別の案件はまとめない。
  問いは `issues` に1件ずつ並べ、それぞれに `recommendation`（おすすめ）を書く。番号は画面が順番どおりに付ける。
  `options` の先頭は「全部おすすめどおり」にする。違う答えにしたい問いだけ、補足に「2はB」のように書いてもらう。
  「B」と書けるように、選べる案を `sub_issues` に「A: …」「B: …」と並べる。
- 人への送信、本番への反映、データの削除、会社としての同意は、1件ずつ別のカードで聞く。
- 答えを受けたら、問いの番号ごとに答えを記録する。
- 推奨案を先に書き、理由を添える。判断する人がカードだけを読んで答えられるようにする。
- `context`・`recommendation`・論点の `recommendation`・`sub_issues` の `detail` は、1文ごとに改行する。
  日付や項目が並ぶときは、1件を1行にする。
  1行が80字（全角1字、半角英数字・記号・スペースは0.5字。URL だけの行は数えない）を超えると、登録を拒否して該当の行を返す。
- すべての選択肢に `effect` を付け、次に何が起きるかを書く。
- やり方を比べて選ぶ判断では、選択肢ごとに、何をするか・利点・懸念を `sub_issues` に1件ずつ並べる。
  `recommendation` や `label` では、本文で中身を書いていない呼び名（「案A」など）を使わず、`sub_issues` と同じ名前で書く。
- 画面は「その他（補足に書く）」を自動で足す。`options` に「別の方法」「その他」を入れない。
- リンクは、判断する人がボードから押して開けるもの（`https://`・`http://`）だけにする。
  ローカルのパス（`file://`、`/Users/`、`/private/`、`/tmp/`）は別の端末から開けないため、
  `sources[].url` にあっても、`context`・`recommendation`・`issues`・`options` の文中にあっても、登録を拒否する。
  手元のファイルを見せたいときは、画面なら `media` に画像を付け、確かめ方なら実行するコマンドを書き、
  資料なら社内限定の共有ページなどに上げて、その URL を貼る。
- 他の人に送るものは宛先と全文を付けて `outbound` に入れる。
- Slack の投稿への返信を扱うカードは、元の投稿のリンクを `sources` に入れる。
  リンクが無いと、判断する人が先に自分で返信しても、見回りがカードを閉じられない。
- 判断する人本人が決めるべきことだけを聞く。エージェントが自分で決めて取り消せる選択は、キューに入れない。
- 判断ごとに変わらないキーを使い、更新したときにカードが重複せず置き換わるようにする。
- 聞き直すときは、新しいキー（`-v2`、`-2` など）を作らず、同じキーで登録し直す。答え済みのカードも判断待ちに戻り、番号は変わらない。
  登録し直すと前の答えと補足が消えるため、先に答えを記録する（agent-desk では `report decided`）。
  返送処理中（`decided`）の間は登録を拒否するため、`delivered` になってから登録する。

### 返信

取り消しできる時間が過ぎると、判断を送ります。
返信の本文は次のとおりです。

```text
[decision-inbox] key=release-date
判断: As recommended（option=approve）
補足: <note, when given>
添付画像: <absolute path of each attached image, one line per image>
承認文案ハッシュ: <sha256 of outbound, when present>
```

判断する人が外部送信案の本文を編集していたら、続けて編集後の全文を書きます。
受け取ったエージェントは、登録したときの本文を使わず、この全文をそのまま使います。
編集していない送信案は、登録したときの本文のままです。

```text
外部送信案の編集: 判断した人が、2件中1件の本文を書き直した。登録したときの本文は使わない。送るときは、次の全文を1文字も変えずに使う。
--- 2件目の編集後の全文（Slack / 宛先: #release）ここから ---
<編集後の全文>
--- 2件目の編集後の全文 ここまで ---
```

`reply_to.kind` が `file` のときは、JSON の `outbound` に承認された送信案の全件、`outbound_edited` に編集の有無が入ります。

#### 補足の画像

判断するときに、補足へ画像を添えられます。
画面の操作は、スクリーンショットを貼ると伝わりやすくなります。

- 補足の入力欄へ貼り付けるか、「添付」で画像を選ぶと添付できます（PC もスマホも同じです）。クリップボードを読める環境では「貼り付け」（クリップボードの画像を貼る）も出ます。
- 添付できるのは PNG・JPEG・GIF・WebP で、1枚20MBまで、1回の判断に10枚までです。HEIC は未対応です。
- 画像は判断を確定する前にサーバーへ送り、`decision_inbox.sqlite3` と同じ場所の `attachments/` に `<sha256><拡張子>` の名前で保存します。同じ内容の画像は1つにまとめます。
- `attachments/` のファイルは HTTP では配信しません。`media/` と違い、カードを削除しても消しません。
- アップロードしたまま判断に使わなかった画像は、サーバーの起動時に消します。対象は、どのカードの判断にも使われておらず、更新から7日以上たったファイルです。判断に使われた画像は消しません。
- 返信には、画像ごとに保存先の絶対パスを `添付画像: <パス>` の1行で添えます。受け取ったエージェントは、そのパスのファイルを開いて読みます。`reply_to.kind` が `file` のときは、JSON に `attachments`（パスの配列）も入ります。
- 画像だけでは「その他」を選べません。「その他」には、補足の文章が必要です。

| `reply_to.kind` | フィールド | 送り方 |
|---|---|---|
| `t3` | `thread_id` | 返信を stdin に渡して `t3 thread send <thread_id> -` を実行する |
| `file` | `path` | 判断を JSON で `path` に書き込む |
| `tmux` | `target` | 登録は受け付けるが、`live` での送信はまだ実装していない。`live` モードではカードがエラーで失敗する |

返信に失敗したカードはエラーの内容とともに `failed` の状態になります。
UI か CLI から再送してください。

#### Issue hook

`DECISION_INBOX_ISSUE_HOOK` に実行ファイルを設定すると、返信を送った後に紐づくチケットを更新できます。
hook は `issue_id` を持つカードについてだけ、`<hook> <issue_id>` の形で実行します。
終了コードが0以外のとき、カードは `failed` になります。
再送すると hook だけを再実行するので、エージェントが同じ返信を2回受け取ることはありません。
hook を設定しない場合、紐づくチケットは UI に表示するだけで、変更しません。
hook を設定すると、`GET /api/health` が `issue_hook: true` を返し、起動時のログに hook のパスが出ます。

### API と CLI

| 操作 | HTTP | CLI |
|---|---|---|
| 作成・置き換え | `PUT /api/cards/{key}` | `bin/decision-inbox put card.json --key <key>` |
| 一覧 | `GET /api/cards?state=open,decided,failed` | `bin/decision-inbox ls` |
| 詳細 | `GET /api/cards/{key}` | `bin/decision-inbox show <key\|#番号\|URL>` |
| 番号で取得（カード・ゴール共通） | `GET /api/items/{number}` | `bin/decision-inbox show <#番号\|URL>` |
| 判断（`attachments` に、アップロード済みの画像の `id` を10件まで指定できる） | `POST /api/cards/{key}/decide` | （UI から行う） |
| 補足に添える画像のアップロード（本文は画像のバイト列。20MBまで。`{"attachment": {"id", "mime", "size", "path"}}` を返す） | `POST /api/attachments` | （UI から行う） |
| 外部送信案の本文の編集（`{"index", "expected", "body"}`。`expected` は、編集を始めたときの `outbound[index]`。同じ送信案が今の `outbound` に無ければ 409）。担当が外した送信案の編集の破棄（`{"discard": <outbound_edits の1件>}`） | `POST /api/cards/{key}/outbound` | （UI から行う） |
| 取り消し（取り消しできる時間内） | `POST /api/cards/{key}/undo` | |
| 失敗した返信の再送 | `POST /api/cards/{key}/retry` | `bin/decision-inbox retry <key>` |
| 取り下げ（任意の `reason` は、`withdraw_reason` に残して画面に出す。任意の `expected_updated_at` が今の `updated_at` と違えば 409） | `POST /api/cards/{key}/withdraw` | `bin/decision-inbox withdraw <key>` |
| 削除 | `DELETE /api/cards/{key}` | |
| 判断ボードの一覧（`tab` は `active` か `history`。`partial` が `true` の項目は一覧に出す分だけで、全文は詳細の API で読む） | `GET /api/board?tab=active` | 判断ボード・`agent-desk` の hook |
| 検索（`q` の語をすべて含み、`project` に属するカードとゴール。どちらかは省略できる。`project` に指定できる名前は、応答と `/api/board` の `projects`。当たったゴールの key は `matched_goal_keys`。`goals` には当たったカードが属するゴールも入る） | `GET /api/search?q=&project=` | 判断ボード |
| ゴールの一覧（紐付くカードの中身つき。`status` はカンマ区切りで複数指定できる） | `GET /api/goals?status=active` | `agent-desk goal list` |
| ゴールの作成・書き換え | `PUT /api/goals/{key}` | `agent-desk goal put` |
| ゴールの進捗の追記 | `POST /api/goals/{key}/progress` | `agent-desk goal progress` |
| ゴールの次に確かめる日の設定（`{"next_check": "2026-12-21"}`。`null` で消す） | `POST /api/goals/{key}/next-check` | `agent-desk goal next-check` |
| ゴールの工程を足す（項目は「ゴールの工程」の節） | `POST /api/goals/{key}/steps` | `agent-desk goal step add` |
| ゴールの工程を書き換える・完了にする（完了は `{"status": "done", "result": "<確かめた結果>"}`） | `POST /api/goals/{key}/steps/{id}` | `agent-desk goal step set`・`goal step done` |
| ゴールの工程を消す | `DELETE /api/goals/{key}/steps/{id}` | `agent-desk goal step remove` |
| ゴールにカードを紐付ける（`"move": true` で別のゴールから付け替える） | `POST /api/goals/{key}/cards` | `agent-desk goal link [--move]` |
| ゴールを completed にする | `POST /api/goals/{key}/complete` | `agent-desk goal complete` |
| ゴールを cancelled（取りやめ）にする | `POST /api/goals/{key}/cancel` | `agent-desk goal cancel` |
| ゴールを閉じる依頼を、猶予の後に `reply_to` へ送る（`option` は `complete` か `cancel`） | `POST /api/goals/{key}/close` | 判断ボードのボタン |
| 猶予中の閉じる依頼を取り消す・送れなかった依頼を再送する | `POST /api/goals/{key}/close-undo`・`close-retry` | 判断ボード |
| ヘルスチェック | `GET /api/health` | |

CLI はサーバーのアドレスを `DECISION_INBOX_URL` または `--url` から読みます。

### テスト

```sh
python3 -m unittest discover -s tests -v
```

### ライセンス

MIT

## desk（bin/agent-desk）

利用者が読むのを「front（会話担当）との会話」と「判断ボード」だけにする仕組み。

decision-inbox と `dev:orchestrator-mode` は変えない。
連絡は別の SQLite（`~/.local/state/agent-desk/desk.sqlite3`）の events に1行で書く。

### 役割と流れ

- front：利用者と話す。依頼は `agent-desk ask` で原文のまま渡す。作業とファイル編集は hook が止める。
- orchestrator：最初の `ask` で起きる。`agent-desk spawn` で worker を起こし（既定は最新の Sonnet・`effort=medium`。`--provider`・`--model`・`--option` で作業ごとに切り替えられる。依頼文に `--project` と別のリポジトリのパスや GitHub の URL があれば止まる。読むだけのリポジトリは `--reads` に挙げる。`~/.claude` の Skill のような、エージェントの設定のディレクトリにあるパスは数えない。`~/.t3/worktrees` などにある worktree のパスは数える）、続きは `agent-desk tell` で同じ worker に頼む。結果を確かめて `delivered` を書く。ファイルの編集ツールは hook が止める（「呼び出し元の確認」の節）。
- worker：作業して、`agent-desk report` で節目を書く。他のスレッドへの送信は hook が止める。

events の行には、作業した worker のスレッドを開くリンクが `担当: [名前](t3-thread://v2/<環境の ID>/<スレッド ID>)` の形で付く。
worker の report には本人のリンクが付く。
orchestrator とプロジェクト別オーケストレーターは、`report --worker <名前>`（繰り返せる）で作業した worker を書く。

front へは通知を送らない。利用者が話しかけたとき、hook が増えた events と未解決のものを渡す。
判断待ちのカードは、`decided` の event が書かれるか、判断ボードで取り下げ・返送済みになると未解決から外れる。判断ボードで確かめられないカードは残す。
`blocked`・`failed`・`delivered`・`needs_decision` のときだけ、起こし文「·」で front を起こす。
front が返事を書いている間は起こさない。jobd の `agent-desk:tick` が毎分判定し直し、返事が終わってもまだ渡していなければ起こす。
利用者が直前に話していても待たない。利用者はその答えを待っていることが多いため。

### 同時に動かす worker の上限と待ち行列

`~/.config/agent-desk/worker-limit` に数字を1つ書くと、同時に動かす worker をその数までに抑える。
0 か、ファイルが無いときは制限しない。書き換えると、次のコマンドと次の `tick` から反映される。

```sh
mkdir -p ~/.config/agent-desk
echo 8 > ~/.config/agent-desk/worker-limit
```

- 上限に達しているとき、`spawn` と、止まっている worker への `tell`・`cycle` は待ち行列（desk の DB の `queue`）に入る。jobd の `agent-desk:tick` が毎分数え直し、空いた分だけ、頼んだ順に始める。
- 数えるのは、開いている全部の desk の、閉じていない worker のうち、T3 で AI が動いているものだけ。承認待ち、裏の処理の終わりを待つ間、止まっているものは数えない。front・orchestrator・プロジェクト別オーケストレーターも数えない。
- 裏の処理が終わって自分で動き出した worker は止めない。そのため、一時的に上限を超えることがある。
- 動いている worker への `tell` は、待たせずに送る。
- `--urgent` を付けると先頭に入る。もう待っている件は、`tell <名前> --urgent` で先頭へ移せる。`close <名前>` で待ち行列から外せる。
- 待っている件と順番は、`agent-desk status` に出る。
- 状態は `t3 thread list` でプロジェクトごとにまとめて読み、一覧に無い worker だけ `t3 thread show` で1件ずつ読む。失敗で止まったスレッドは `show` に10秒以上かかることがあるため。
- T3 で状態を読めない worker は、動いていると数える。1つも読めない間は、何も始めずに待ち行列に残し、`tick` は失敗で終わる。
- 待ち行列から始められなかった件は、頼んだ側に理由と依頼文を知らせて外す。開始の途中で止まり、始まったか分からない件も、2重に起こさないように、やり直さず知らせる。

作業用環境や全件テストのような重い処理は、worker が macOS の `lockf -k` で1件ずつ動かす。使い方は `roles/worker.md` にある。

### プロジェクト別オーケストレーター

1つのプロジェクトの件を受け持ち、自分の配下の worker を起こすスレッド。今ある T3 のスレッドを、orchestrator が登録する。

```sh
agent-desk project add app-a <スレッド ID> --path /repos/app-a --send-to <返信先のスレッド ID> --adopt <今ある worker> --guide <進め方のファイル> --dry-run
agent-desk tell app-a "<依頼文>"
agent-desk project remove app-a
```

- DB の上では worker のまま登録し、`projects` に名前・パス・スレッドを残す。前の版の agent-desk は `projects` を読まないので、そのまま開ける。
- 登録したプロジェクトの worker は、orchestrator の `spawn` では起こせない。断る文に、そのリポジトリを受け持つ名前を全部出す。
- `--path` は繰り返して指定できる。どのリポジトリの worker も起こせる。1つ目が `spawn` の既定で、ほかは `spawn --project <パス>` で選ぶ。登録し直すときに `--path` を渡すと全部を置き換え、省くと今のまま残す。
- 同じリポジトリを、用途の違う複数の名前で登録できる。
- orchestrator に知らせるのは、依頼1件ごとの結果（`done`・`blocked`・`failed`）だけ。配下への指示と成果の確認は、プロジェクト別オーケストレーターで終わらせる。
- 判断カードの答えは、カードを作ったプロジェクト別オーケストレーターが直接受け取る。`needs_decision` と `decided` は orchestrator に送らず、events に残す。orchestrator は `agent-desk status --limit 100` と `agent-desk show <id>` で後から読む。
- 答えの出たカードに `decided` が書かれないまま2時間たつと、プロジェクト別オーケストレーターに知らせ直す。答えの記録が残らないと、orchestrator が後から読めないため。
- 担当するゴールを自分で作り、進め、閉じる（「ゴール」の節）。
- 配下の報告はプロジェクト別オーケストレーターだけに届き、front と orchestrator には知らせない（`agent-desk status` では読める）。cleanup で知らせた後も止まったままなら、orchestrator にも送る。
- `tell` で渡した依頼には event の番号が付く。プロジェクト別オーケストレーターは `report --for <event>` で、どの依頼の報告かを書く（どれでもなければ `--for 0`）。続きの指示は `tell --for <event>` で、元の依頼の番号のまま渡す。
- `--guide` のファイルの本文は、役割の指示と一緒に毎回渡す（`agent-desk role` と、会話の圧縮後）。そのプロジェクトだけの進め方を書く。
- worker と違い、判断カードを作れる。会話からの回答（`decide`）は、カードの返送先が、カードを作ったスレッドのときだけ通す。
- スレッドへの送信は `--send-to` の先だけを hook が通す。
- `dev-loop` の台帳（`.claude/dev-loop/state/questions/*/pending/`）に増えた未回答の問いを、cleanup の間隔で知らせる。今ある問いの一覧は `agent-desk role` でも出す。見るのは1つ目の `--path` だけ。ループ名とファイル名が英数字と `.`・`_`・`-` だけの問いを扱い、ほかは標準エラーに出して飛ばす。
- 登録は desk ごとで、ほかの desk の `spawn` は止めない。プロジェクトの名前は、全部の desk を通して1つだけ使える。
- 登録を外すと、途中だった依頼の一覧を出す。前の版に戻すときは、先に登録を外す。
- スレッドが失敗で止まると、`agent-desk tick` が1回だけ再開を頼む。戻らないとき、中断されたとき、10分続けて状態を読めないときは、orchestrator に1回知らせる。

### 巡回（cycle）

同じ worker に、決まった依頼を繰り返し頼む。jobd などの定期実行だけが呼ぶ。desk のスレッドからは hook が止める。

```sh
agent-desk cycle <worker の名前> - < prompt.md
```

- 前の巡回が動いている間（裏の処理が残っている間を含む）は頼まない。60分（`--max-busy`）を超えたら知らせる。
- 失敗や中断で止まっていれば、次の巡回を頼む。2回続いたら知らせる。次に無事に終えると、知らせは未解決から消える。止めたいときは定期実行を止める。残った知らせは、orchestrator が `agent-desk answered <event>` で閉じる。閉じた後も失敗が2回続けば、新しく知らせる。実行の間隔は `--max-busy` より短くする。
- T3 を読めないときは、終了コード1で終わる。
- 巡回している間（最後の依頼から1時間以内）は、片付けの候補にしない。worker が書いた blocked と failed は、ほかの worker と同じく知らせ直す。

### 判断を会話でも答える

判断待ちのカードの中身は判断ボードだけに出し、front の会話にはカードの題と判断ボードのリンクだけを出す。利用者はどちらで答えてもよい。
カードの中身を会話に並べると、会話が読みにくくなるため。

- orchestrator が `report needs_decision --card <key>` を書くと、agent-desk は判断ボードからカードを読み、写しを desk の DB（`decision_cards`）に残す。カードが無い、または判断待ち（owner が human で state が open）でなければ report を断る。
- front を起こし、次の hook でカードの題と判断ボードのリンクを渡す。送信を伴うカードは、送り先も1行ずつ渡す。背景・論点・選択肢・画像と動画・送る本文は渡さない。渡した時刻も残す。
- 会話に出すリンクは、そのカードが直接開く `<アドレス>/items/<number>` で、カードごとにカードの行の下へ出す。events と未解決の行（front への受け渡し、`status`、`show` など）にも、`[card <key>]` の後ろに同じ URL を空白で区切って添える。番号は report のときに `decision_cards` へ残す。番号が分からないときは、ボードのトップの URL を出す。
- 出すのは `DECISION_INBOX_URL`（Mac 用）の1行。iPad・スマホから開けるアドレスを設定すると、その1行も並べて出す。Mac が Tailscale の DNS を使わない設定だと、`tailscale serve` の名前を Mac では開けないため、置き換えずに両方を出す。
- 利用者が会話で答えたら、front が `agent-desk decide <key> <option> [--note]` を呼ぶ。agent-desk は判断ボードの `POST /api/cards/{key}/decide` を呼び、猶予・返送・`outbound_hash` の照合はボードが今までどおり行う。
- decide は次のときに断る。
  - 題を渡した後に、利用者がまだ話していない（起こし文「·」のターンを含む）
  - 渡した後にカードの中身が書き換えられた（利用者が判断ボードで送る本文を編集したときを含む）。題とリンクを返し、判断ボードで読み直してから、もう一度答えてもらう
  - カードが判断ボードで回答済み。ボードでの回答を返す
- 照合には、front に渡した時点の `outbound_hash` を送る。回答時に読み直した値は使わない。
- ボードは open 以外のカードの決定を 409 で断るので、ボードと会話で二重に答えても、orchestrator への返送は1回だけ。

判断ボードのアドレスは `DECISION_INBOX_URL`（既定 `http://127.0.0.1:18780`）から読む。

iPad・スマホ用のアドレスは、`~/.config/agent-desk/board-public-url` に1行で書く。
hook、jobd、front のシェルのどこから起きても同じ値を読み、次に渡すカードから反映される。
動いている front が読み込み済みの役割の指示は、会話の圧縮後か `agent-desk role` を実行したときに新しくなる。

```
mkdir -p ~/.config/agent-desk
echo 'https://my-mac.example.ts.net:18780' > ~/.config/agent-desk/board-public-url
```

### ゴール

ゴールは、利用者の依頼の目的1つ（例:「役会資料を提出できる状態にする」）。
カードは「今だれが動くか」を表し、ゴールは「依頼の目的が達成されたか」を表す。
カードを閉じても、目的を達成するまでゴールは開いたまま残る。

- 項目はタイトル・説明・状態（active・completed・cancelled）・日付つきの進捗・期限・閉じる依頼の返送先（`reply_to`）と、紐付くカード。
- 期限の種類（`deadline_kind`）は、`fixed`（動かせない）・`agreed`（利用者と合意した）・`tentative`（担当が仮に置いた）の3つで、`goal put --deadline-kind` で書く。書いていない期限は仮として扱う。種類を書かずに日だけを変えると、仮に戻る。画面では、仮の時期を破線で囲み、過ぎても「遅れ」と出さない。
- 任意の項目として、達成条件（`done_when`）・確かめる場所（`verify_at`）・次に確かめる日（`next_check`）を持てる。
- ゴールにするのは、完了条件・期限（または目標時期）・次の工程の3点がそろうものだけ。`goal put` で新しく作るときは `--done-when`・`--deadline`・`--next-step`・`--next-step-at` が必須で、欠けるか、次の工程の日が期限より後なら作らない。有無と日付の前後だけを見て、中身は判定しない。
- `--next-step` は、最初の工程を1つ登録し、その日を「次に確かめる日」にする。予約やカードが無くても、当日まで「要確認」にしないため。工程が1つも無い今あるゴールにも使える。同じ題と日の工程があれば何もしないので、失敗したコマンドはそのまま打ち直せる。2つ目からは `goal step add` で足す。
- `goal put` で省いた説明・期限・達成条件・確かめる場所は、登録済みの値が残る。説明と確かめる場所は空文字を渡すと消える。期限と達成条件は消せない。
- 保存先は判断ボードの SQLite（`goals`）で、desk ごとに分けない。desk を作り直しても残る。
- hook は、front には毎ターン、orchestrator とプロジェクト別オーケストレーターには依頼や報告が届くたびに、active のゴールを渡す。プロジェクト別オーケストレーターに渡すのは、自分の担当だけ。
- 判断ボードの「ゴール」の「進行中」は、「要対応・今日」（あなたの番・遅れ・止まり・今日）と「順調」に分ける。「あなたの番」は、判断待ちのカードがあるか（工程に付けたカードも含む）、`--needs-user yes` の工程がその日になるか進行中のときに出る。達成条件・期限・次の工程のどれかが無いゴールは折りたたむ。「完了・取消」には completed・cancelled のゴールが並ぶ。カードには属するゴールの名前が出る。
- ゴールの「完了にする」「やめる」は、判断と同じ猶予の後に `reply_to` へ閉じる依頼を送るだけで、ゴールは閉じない。
- ゴールの担当は desk の DB（`goal_owners`）に残す。記録の無いゴールは orchestrator の担当。閉じる依頼の返送先は、担当のスレッドにする。
- プロジェクト別オーケストレーターが書けるのは、自分で作ったゴールと、`agent-desk goal assign <key> <プロジェクト名>` で渡されたゴールだけ。orchestrator はすべてのゴールに書ける。orchestrator が `goal put` しても担当は変わらない。
- プロジェクト別オーケストレーターのスレッドを替えると、担当の active のゴールの返送先も新しいスレッドへ移る。登録を外すと担当は orchestrator に戻る。判断ボードに届かず返送先を変えられなかったときは、対象のゴールと直し方を警告に出す。担当の記録は残る。
- 作り方と閉じ方は `roles/orchestrator.md` と `roles/project.md` にある。

#### ゴールの工程（これまで・これから）

どのゴールにも工程を登録し、終わるまで次の工程を1つ以上残す。
詳細には「これから」と「これまで」が1本のタイムラインで出る。「これまで」は、終わった工程と進捗を新しい順に混ぜ、直近の3件より前は折りたたむ。
一覧には、終わった工程の数と、次の工程が1行出る。

```sh
# 予約した作業。日時は予約の時刻になり、予約を動かすと工程の日時も動く
agent-desk goal step add <goal> "架空商事へ完了を連絡する" --schedule <scheduledTaskId>
# 判断カードの答えを待つ作業。カードがゴールに付いていなければ、一緒に付ける
agent-desk goal step add <goal> "控えを消す" --at 2027-01-25 --card <card>
# 利用者の操作が要る作業（判断カードで聞く作業には要らない）。その日になるか、--status doing にすると、画面に「あなたの番」と出る
agent-desk goal step add <goal> "本番に出す日を決めてもらう" --at 2027-01-06 --needs-user yes
# 外の人の作業。次に確かめる日が必須
agent-desk goal step add <goal> "データの写しを消してもらう" --waiting-on 架空商事 --next-check 2027-01-05
# もう終わった作業。--at が終わった日時になる
agent-desk goal step add <goal> "本番に出した" --at 2026-12-23T14:06 --done "本番の画面で確かめた" --link <PR の URL>

agent-desk goal step list <goal>
agent-desk goal step done <goal> <工程の番号> "<確かめた結果>" --link <URL>
agent-desk goal step set <goal> <工程の番号> --at 2027-01-08T10:00
agent-desk goal step remove <goal> <工程の番号>
```

`set` は、省いた項目を残し、`none` で消す。`--link` は前からあるリンクに足す。

| 状態 | 当てはまる工程 |
|---|---|
| 完了 | 担当が結果を書いた |
| 進行中 | 担当が `--status doing` にした、カードが付いている、または予約が動いて結果の報告を待っている |
| 予約済み | T3 の予約が、これから動く |
| 止まり | 日時を過ぎた、予約が動かなかった・失敗した・止められた・消えた、または担当が `--status stopped --note "<理由>"` にした |
| 予定 | どれでもない |

- 予約が動いても、カードの答えが出ても、工程は完了にしない。完了にするのは、担当が結果を書いたときだけ。
- 1つの工程の日時は、`--at` か予約のどちらか1つで決める。予約を後から付けると、前の `--at` は消える。
- 工程に付いていないカードは、ゴールに付いていれば自動で並ぶ。取り下げた判断カードは出さない。
- 付けられる予約は、T3 Code の1回だけの予約（`schedule_task` の `runAt`）。T3 Code は無事に終わった予約を消すため、消えた時点で予約の時刻を過ぎていれば「動いた」、過ぎていなければ「消えた」として扱う。
- 終わっていない工程が残るゴールは、completed にできない。cancelled にはできる。

次の工程は画面に「要確認」と出し、`agent-desk tick` が10分ごとに見て、ゴールの担当へ知らせる。同じ工程の同じ理由は6時間ごとに知らせ直す。

- 日時を過ぎたのに完了になっていない。日付だけの工程は翌日から、時刻のある工程は1時間後から。
- 日時があるのに、予約・カード・次に確かめる日のどれも無い。
- 次に確かめる日を過ぎた。
- 予約が動かなかった、失敗した、止められた、消えた。

次に確かめる日の当日は、「要確認」にせず普通の色で「今日確かめる」と出し、担当へは知らせる。時刻のある工程は、その時刻から1時間後に「要確認」になる。

遅れた工程に先の「次に確かめる日」を付けると、その日まで遅れを知らせ直さない。画面には遅れとして残る。
まだ来ていない日時より後の「次に確かめる日」は登録できない。期限を過ぎた知らせが、確かめる日まで止まるため。
週1回の棚卸しは、残りの工程すべてに日付があるゴールを「動きが無い」「カードがすべて判断済み」では選ばない。工程の知らせと重なるため。

#### ゴールの棚卸し

ゴールが開いたまま溜まらないよう、jobd の `agent-desk:goal-review`（`agent-desk goal-review`）が週1回、確かめるゴールの材料を、担当の orchestrator かプロジェクト別オーケストレーターに知らせる。

- desk ごとに、その月に最初に送れた回は active の全件、ほかの回は次のどれかに当たるゴールを対象にする。
  - 完了条件・期限・次の工程（終わっていない工程）のどれかが無い
  - 期限切れ
  - 最後の進捗（無ければ作成）から3日以上たっている
  - 紐付くカードが1枚以上あり、すべて判断済みか取り下げ済み
- 次に確かめる日が先のゴールは、その日まで対象から除き、除いたことだけを書く。完了条件・期限・次の工程のどれかが無いゴールは除かない。
- 材料は event（actor は `goal-review`）の本文に担当ごとに残し、1行で知らせる。答えた記録が無ければ、orchestrator の分は cleanup が1回知らせ直し、プロジェクト別オーケストレーターの分はほかの依頼と同じ間隔で知らせ直す。
- プロジェクト別オーケストレーターへ送れなければ、その分を orchestrator へ送る。
- 対象が無い回は何も送らない。送れなかった回は event を残さず、失敗で終わる。送信が時間切れになった回は、届いたか分からないため event を残す。
- 達成したか、要らなくなったかは判定しない。担当が実物で確かめて決める。

### worker の片付け

jobd の `agent-desk:tick` が10分ごとに、次のものを orchestrator へ `[agent-desk] cleanup` で知らせる。
同じ worker の片付け候補は6時間ごとに知らせ直す。

- done を書いて30分動きが無く、スレッドが実行中でない worker
- blocked・failed のまま2時間動きが無く、スレッドが実行中でない worker
- report を書かずに（または progress のまま）T3 スレッドが失敗・中断（30分）・完了（2時間）で止まった worker
- 閉じたが settle されていない worker（6時間ごとに知らせ直す）
- 答えた記録（`--answers`・`answered`）の無い、30分以上前の依頼（orchestrator が受けた、front・受付・ゴールの棚卸しの依頼。1回だけ）

worker を閉じるかは orchestrator が決める。
done の後に別件の delivered が書かれることがあり、機械では仕事の終わりを決められないため。
orchestrator は `t3_thread_organize` で settle して `agent-desk settled <名前>` を書く（旧名 `archived` も互換のため受け付ける）。t3 CLI には settle が無い。
閉じた worker の blocked は、未解決として front に渡さない。閉じた worker が report を書くと、閉じた状態を戻す。

### 受付（intake）

定期実行（jobd の `agent-desk:intake`。例: 平日7〜19時は5分ごと、平日22時と土日12時・20時は25分間）が、受付の新着を desk の依頼にして、受付を受け持つプロジェクト別オーケストレーターへ渡す。
受け持ちがいなければ orchestrator へ渡す。受け持ちは `agent-desk project add <名前> <スレッド ID> --intake` で決め、`--no-intake` か `project remove` で外す。desk で1つだけで、別の名前に付けると移る。
受付のスクリプト（出どころの実行と、重複を除く台帳を扱う `intake.py` など）は、環境変数 `AGENT_DESK_INTAKE_SCRIPT` で指定する。未設定のときは `agent-desk intake` だけが使えず、他のコマンドはそのまま動く。

- `intake.py poll` で出どころ（GitHub、jobd の失敗、メール巡回、Notion の Issue Queue）を見る。
- 台帳で new・routed のまま desk に渡していない件を、1件ずつ依頼（actor は `intake`）にする。
- 期限・再確認・出どころの失敗の知らせも依頼にする。
- 30分ごとに、下の「見回り」を担当の worker へ頼む。担当が台帳へ `add` した件は、次の回に依頼になる。

Slack のスタンプ依頼は、reaction-intake が Issue Queue へ積み、Issue Queue の出どころから届く。
見極めと任せ先は、依頼を受け取った側が決める。進め方は `roles/intake.md` にあり、`agent-desk role` が受け取る側にだけ渡す。
orchestrator が受け取った依頼は、front が他の依頼と同じく status と未解決の一覧で見る。
プロジェクト別オーケストレーターが受け取った依頼は、`report done --for <event>` か、何件かをまとめて `report done --answers <event> --answers <event>` で閉じる。知らせる結果の無い件は `agent-desk answered <event>` で閉じ、orchestrator には知らせない。答えの無いまま2時間たつと、本人に知らせ直す。スレッドへ送れなかった依頼は、orchestrator が受け持つ。
受け持ちを変えても、渡し済みの依頼は前の受け持ちに残り、答え終わるまで進め方も `agent-desk role` に出る。
open の desk が無いあいだは何もしない。

#### 見回り

`agent-desk intake` は30分ごとに `[agent-desk] sweep` を見回りの担当（worker）へ直接送る。
受付の受け持ちを通さないので、新着の無い回に受け持ちの会話は動かない。
担当は `agent-desk sweep assign <worker の名前>` で決める。使えるのは orchestrator と、その worker を配下に持つプロジェクト別オーケストレーター。
担当の進め方は `roles/sweep.md` にあり、`agent-desk role` が担当にだけ渡す。

- コネクタでしか読めない出どころ（Slack など）の新着を、担当が台帳へ入れる。
- 利用者が人に頼んで返事を待つ投稿を `agent-desk sweep wait` で覚え、`sweep waits` で毎回読み直して、メンションの無い返信とリアクションも台帳へ入れる。返事がそろったら `sweep answered` で外す。14日たったものは、もう1回読んでから外れる。外した投稿は戻らない。
- 答え待ちと外部の返事待ちのカードのうち Slack のスレッドを扱うものを `agent-desk sweep cards` で並べ、元のスレッドを読む。外部の返事待ちのカードは閉じず、返事を `sweep tell` で担当へ知らせる。
  - 利用者が返信済みで、問いが済んでいれば `sweep close` で閉じる。
  - 閉じるか迷うときと、カードの前提が変わったときは `sweep tell` で担当へ知らせ、カードは開いたままにする。同じ投稿では1回だけ知らせる。
- 終わりを `sweep done` で記録する。次の範囲は、終えた回を頼んだ時刻から始まる。終わらなかった回の範囲は、次の回へ持ち越す。

`sweep close` は、次のどれかに当たるカードを閉じない。返信を書いた人と、問いが済んだかは、担当が Slack を読んで確かめる。

- 答え待ちではない。
- 返信が、カードの指すスレッドの中に無い。スレッドは、`sources`・`issue_url`・`outbound` の宛先にある Slack のリンクと、`outbound` の宛先に書いたチャンネル ID と ts で見分ける。
- 返信が、カードの最後の更新より前にある。または、確かめてから閉じるまでの間にカードが更新された。

閉じたカードは「取り下げ」になり、理由と返信のリンクが判断ボードに残る。選択肢や送信文を承認した扱いにはならない。
カードの返送先のスレッドにも、同じ理由とリンクを送る。閉じ間違えたら、同じキーで登録し直すと判断待ちに戻る。

見回りが黙って止まらないよう、次のように知らせる。

- 担当がいない、閉じている、T3 で読めない、送れない、待ち行列で60分以上待っている: 受付の受け持ち（送れなければ orchestrator）へ、30分ごとに `[agent-desk] sweep を頼めない` と理由を送る。
- 60分を超えて終わらない、2回続けて途中で止まったか `sweep done` を書かなかった: `agent-desk cycle` の巡回と同じく、担当の blocked として1回知らせる。

担当のモデルが worker の既定（`AGENT_DESK_T3_WORKER_START_ARGS`、未設定なら Sonnet）と違えば、頼む前に戻す。

### 呼び出し元の確認

CLI は環境変数 `T3CODE_THREAD_ID` でスレッドを知るが、この値はコマンド側で書き換えられる。
そのため pre-tool hook が、本物のスレッド ID で Bash の呼び出しを `bash_calls` に記録する。
CLI は60秒以内の記録があるときだけ、そのスレッドとして動く。
例えば worker が `T3CODE_THREAD_ID=<orchestrator> agent-desk tell ...` と打っても、記録は worker のものなので断る。
worker の Bash は、`T3CODE_THREAD_ID`・`AGENT_DESK_`・`desk.sqlite3`・`agent-desk/members` を含むコマンドも hook が止める。

orchestrator のファイル編集ツール（Edit・Write・apply_patch など）は hook が止める。作業を抱えると、利用者への返事が遅れるため。

- 通すファイル: 一時ディレクトリにあり、Git リポジトリの外のもの。判断カードの JSON や依頼文を書くために使う。ほかに通すディレクトリは `~/.config/agent-desk/orchestrator-writable-dirs` に1行1つで書く。
- 通すとき: `agent-desk spawn` が T3 のエラーで失敗してから30分と、DB を開けないとき。`--provider`・`--model`・`--option` を付けた spawn の失敗は、指定の誤りかもしれないため数えない。担当を起こせないまま、誰も直せなくなるのを防ぐため。spawn が成功すると、また止める。
- 止めないもの: Bash。シェルのコマンドで書き込むことは防げない。止めると、カードの登録と結果の確認もできなくなるため。

DB を開けずに pre-tool hook が失敗したときは、desk のスレッドだけツールを止める。orchestrator は、agent-desk を直せるように止めない。ただし Codex の orchestrator は、T3 の状態 DB も読めないとスレッドを見分けられず、止まる。
desk のスレッドかどうかは、DB とは別の `~/.local/state/agent-desk/members/` のファイルで見分ける。
desk に関係ないスレッドは、DB の障害でも止めない。

front は、`t3_thread_send` で自分の desk の orchestrator にだけ直接送れる。
`agent-desk` が壊れたときに、依頼を渡す手段が無くなるのを防ぐため。
`threadId`・`message`・`clientRequestId`・`mode`（`auto` か `queue`）以外の引数が付いた送信は止める。orchestrator の作業を中断したり、文脈を消したりさせないため。
DB を開けないときと DB のファイルが消えたときの宛先は、上の `members/` のファイルに残した orchestrator のスレッド ID で確かめる。
このスレッド ID は、orchestrator が最初に起きたとき、引き継いだとき、front がツールを使うときに書き直す。
ツールを止めたときの文面にも、この送り先を書く。

同じユーザーで動くプロセスは DB を直接書けるため、悪意のあるエージェントまでは防げない。
エージェントの取り違えと、指示に紛れた書き換えの指示を止めるための仕組みとして使う。

### 始め方（Claude Code）

macOS、Python 3.10 以降、T3 Code、ログイン済みの Claude Code が要る。
リポジトリのルートで順に実行する。

1. 2つの CLI を PATH の通った場所へリンクする。

   ```sh
   mkdir -p ~/.local/bin
   ln -sfn "$PWD/bin/agent-desk" "$PWD/bin/decision-inbox" ~/.local/bin/
   ```

2. `~/.local/bin` が PATH に無ければ足して、T3 Code を起動し直す。

   ```sh
   echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
   source ~/.zshrc
   ```

3. Claude Code の hooks を登録する。

   ```sh
   python3 bin/install-claude-hooks
   ```

   登録先は `$CLAUDE_CONFIG_DIR/settings.json`（未設定なら `~/.claude/settings.json`）。
   既存の hooks は残し、同じコマンドは重ねて登録しない。

4. 確かめる。`agent-desk --help` の1行目に `usage: agent-desk` と出ればよい。

5. 判断ボードを起動する（「起動」の節）。

   ```sh
   python3 serve.py
   ```

6. `agent-desk tick` を毎分動かす。
   front が返事中だった知らせの再送、待っている worker の開始、片付けの通知は tick が行う。
   [jobd](https://github.com/hanafusay/jobd) を使う場合は、次を `~/.config/jobd/jobs.d/agent-desk.yaml` に置き、`jobctl reload` で読み込む。
   パスは agent-desk を置いた場所に置き換える。

   ```yaml
   - kind: scheduled
     id: agent-desk:tick
     title: agent-desk の起こし判定（毎分）
     enabled: true
     schedule: {type: interval, everySeconds: 60}
     timeoutSeconds: 50
     exec:
       command: [/Users/you/agent-desk/bin/agent-desk, tick]
       resultProtocol: exit-code
   ```

orchestrator を起こすときの最初の行には、`~/.config/agent-desk/orchestrator-command` に書いたコマンドを置く。
ファイルが無ければ、`dev` プラグインの `orchestrator-mode` をユーザー単位で入れている場合だけ `/dev:orchestrator-mode` を置く。
どちらも無ければ何も置かず、orchestrator は `agent-desk role` の役割の指示だけで動く。

### 使い方

1. T3 Code で新しいスレッドを作り、チャットに `agent-desk front` とだけ打って送る。
   別のスレッドや `t3` CLI から送った発言では登録しない（エージェントが自分で front を増やせないようにするため）。
2. そのスレッドに、普段 orchestrator に頼む作業を頼む。

### front を別のスレッドへ引き継ぐ

1. T3 Code で新しいスレッドを作る（まだ `agent-desk front` は送らない）。
2. orchestrator が `agent-desk handover <新しいスレッド ID> --dry-run` で、登録を変えずに引き継ぐ件数と旧 front が動いていないかを確かめる。
3. 旧 front が返事を書き終えてから、orchestrator が `agent-desk handover <新しいスレッド ID>` を実行する。

desk・orchestrator・worker・events・判断カード・ゴールは変えず、front の登録だけを新しいスレッドへ移す。
旧 front が読んでいない events は、新しい front の未読として残る。
新しい front の最初の発言では、役割・直近の events・旧 front へ渡し済みのものも含めた判断待ちのカードを渡す。
旧 front のスレッドは desk から外れ、普通のスレッドに戻る。完了や削除はしない。
戻すときは、旧 front のスレッド ID で同じコマンドを実行する。

### Codex で使う

T3 Code の Codex にも、ユーザー単位で3種類の hooks を登録する。
リポジトリのルートから実行する。

```sh
python3 bin/install-codex-hooks
```

登録先は `$CODEX_HOME/hooks.json`（未設定なら `~/.codex/hooks.json`）。
既存の hooks は残し、同じコマンドは重ねて登録しない。
Codex の `/hooks` で agent-desk の SessionStart・UserPromptSubmit・PreToolUse を確認して trust し、セッションを再開する。
信頼の記録はインストーラーでは書き換えない。
未承認の hooks は Codex が実行しないため、CLI は呼び出し記録が無いとして拒否する。

Codex の `exec_command` は hooks に `Bash` と `tool_input.command` として届くため、Claude Code と同じ呼び出し元確認を使う。
`apply_patch` と Codex 形式の T3 MCP 名にも役割ごとの制限を適用する。
T3 Code は Codex の app-server を全スレッドで共有し、`T3CODE_THREAD_ID` をシェルのコマンドにだけ渡す。
そのため hook の環境変数には `T3CODE_THREAD_ID` が無い。
hook は Codex が渡す `session_id`（Codex のスレッド ID）を、T3 Code の記録（`~/.t3/userdata/statev2.sqlite`）で T3 のスレッド ID に引き直す。
CLI は今までどおり、コマンドに渡る `T3CODE_THREAD_ID` を使う。
T3 Code の更新でこの記録の形が変わると、Codex のスレッドだけ呼び出し元を確かめられなくなる。
既存スレッドのプロバイダーを切り替えた場合も、同じ desk の役割と履歴を引き継ぐ。

動作確認は、登録したスレッドで AI に `agent-desk status` を実行させる。普通の端末から実行すると、呼び出し元を確かめられないため失敗する。
orchestrator と worker を新規作成するプロバイダーは `AGENT_DESK_T3_START_ARGS`・`AGENT_DESK_T3_WORKER_START_ARGS` の設定に従うため、front の切り替えだけでは変更されない。
仕様の根拠は [Codex hooks](https://learn.chatgpt.com/docs/hooks) の「Tool coverage」「Review and trust hooks」を参照。

### Antigravity（Gemini）で使う

T3 Code の Antigravity（Gemini 4 Neon など）にも、3種類の Lifecycle Hooks（`SessionStart`・`PreInvocation`・`PreToolUse`）を登録する。
リポジトリのルートから実行する。

```sh
python3 bin/install-antigravity-hooks
```

登録先は `~/.gemini/config/hooks.json` と、T3 Code が参照する `~/.t3/userdata/providers/antigravity/*/config/hooks.json`。
既存の hooks は残し、`agent-desk` の設定だけを冪等に書き込む。
`PreInvocation` はターン最初の呼び出し（`invocationNum == 0`）だけで文脈を注入し、`PreToolUse` は `run_command` の `CommandLine` を `bash_calls` に記録する。
環境変数 `T3CODE_THREAD_ID` が hook へ渡らない場合も、`conversationId` を T3 Code の記録（`~/.t3/userdata/statev2.sqlite`）で T3 のスレッド ID に引き直す。
`edit_file`・`write_file`・`invoke_subagent`・`call_mcp_tool`（`t3-code` の `t3_thread_send`・`delegate_task` など）にも役割ごとの制限を適用する。

### 外し方

`~/.claude/settings.json` の hooks から、`agent-desk/bin/agent-desk hook` を含む3件を消す。
`~/.local/bin/agent-desk` と `~/.local/bin/decision-inbox` のリンクを消す。
jobd の `agent-desk:tick`・`agent-desk:intake`・`agent-desk:goal-review` を止める。

### テスト

```
python3 -m unittest discover -s tests
```

### 環境変数

モデルの `opus`・`sonnet` は T3 Code の別名で、T3 Code のモデル一覧にあるその系列の最新の版を指す。
版を固定するときは `claude-opus-5-5` のように番号まで指定する。

| 名前 | 既定 | 内容 |
|---|---|---|
| `AGENT_DESK_DB` | `~/.local/state/agent-desk/desk.sqlite3` | SQLite の場所 |
| `DECISION_INBOX_PUBLIC_URL` | 未設定 | iPad・スマホ用の判断ボードのアドレス。設定すると `~/.config/agent-desk/board-public-url` より優先する。空文字なら Mac 用のリンクだけを出す |
| `AGENT_DESK_ORCHESTRATOR_COMMAND` | 未設定 | orchestrator の最初の行に置くコマンド。設定すると `~/.config/agent-desk/orchestrator-command` より優先する。空文字なら何も置かない |
| `AGENT_DESK_T3_START_ARGS` | `--provider claudeAgent --model opus --option effort=medium` | orchestrator を起こすときの `t3 thread start` の引数（`AGENT_DESK_T3_WORKER_START_ARGS` 未設定で本変数だけ指定したときは worker にも適用する） |
| `AGENT_DESK_T3_WORKER_START_ARGS` | `--provider claudeAgent --model sonnet --option effort=medium` | worker を起こすときの `t3 thread start` の引数。`spawn` の `--provider`・`--model`・`--option` は、この中の同じ引数を差し替える |
| `AGENT_DESK_WORKER_LIMIT` | 未設定 | 同時に動かす worker の上限。設定すると `~/.config/agent-desk/worker-limit` より優先する。0 なら制限しない |
| `AGENT_DESK_CLEANUP_INTERVAL_SECONDS` | `600` | worker の片付けを判定する間隔 |
| `AGENT_DESK_CLEANUP_RESEND_SECONDS` | `21600` | 同じ worker の片付け候補・未 settle を知らせ直す間隔（秒） |
| `AGENT_DESK_CLEANUP_IDLE_SECONDS` | `1800` | delivered 済みの worker を閉じるまでの、最後の event からの秒数 |
| `AGENT_DESK_STALE_BLOCKED_SECONDS` | `7200` | blocked・failed の worker について orchestrator に聞くまでの秒数 |
| `AGENT_DESK_PROJECT_RESUME_GRACE_SECONDS` | `120` | プロジェクト別オーケストレーターに再開を頼んでから、戻ったかを判定するまでの秒数 |
| `AGENT_DESK_PROJECT_UNREADABLE_SECONDS` | `600` | プロジェクト別オーケストレーターの状態を読めないまま、orchestrator に知らせるまでの秒数 |
| `AGENT_DESK_SPAWN_FAILURE_EDIT_SECONDS` | `1800` | spawn が T3 のエラーで失敗した後、orchestrator の編集ツールを通す秒数 |
| `AGENT_DESK_INTAKE_SCRIPT` | 未設定 | `agent-desk intake` が呼ぶ受付スクリプトのパス。未設定のときは受付機能を使えない |
