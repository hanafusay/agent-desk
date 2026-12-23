# agent-desk の開発

判断ボード（`serve.py`・`app/`・`bin/decision-inbox`）と desk（`bin/agent-desk`・`roles/`）の2つがある。
`bin/agent-desk` は全セッションの hooks から呼ばれるため、壊すとすべてのセッションに出る。変えたら `python3 -m unittest tests/test_agent_desk.py tests/test_projects.py tests/test_project_goals.py tests/test_goal_review.py` を実行する。

最初に README.md を読む。
カードは README.md の「よいカードの書き方」に従って書く。

サーバーはループバックアドレスだけで待ち受ける。
他のアドレスで bind するオプションを追加しない。
動いているエージェントが依存しているため、カードのフィールド、API のフィールド名、返信の本文は変えない。
SQLite のカラム名を変えるときは、既存のデータベースに起動時に適用するマイグレーションを同時に入れる。
カラム `t3_delivered` と `notion_sync_status` は、既存のデータベースをそのまま開けるように元の名前のままにしている。
API ではこの2つをそれぞれ `reply_delivered` と `issue_sync_status` として返す。

特定の利用者に固有のもの（パス、トークン、チケット管理システム、ラッパー）は、このリポジトリに入れない。
環境変数か issue hook で渡す。
hook・jobd・front のシェルのどこから起きても同じ値が要るものは、`~/.config/agent-desk/` のファイルから読む。
テストと例には、架空のプロジェクト、人物、ID を使う。

変更のたびにユニットテストを実行する。
テストは返信の送信処理とチケットの更新処理を差し替えるので、実際のスレッドには送らない。
UI を変えたら、実際のページをデスクトップの幅と 390px の幅で確認する。
スマホでは、メモの入力中に詳細ペインを描画し直すと textarea が消え、キーボードが閉じる。
そのため、詳細ペインは選択中のカードかその内容が変わったときだけ作り直す。
