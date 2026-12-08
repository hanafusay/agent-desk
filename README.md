# agent-desk

利用者が読むのを「front（会話担当）との会話」と「判断ボード」だけにする仕組み。
設計は assistant の `context/個人/判断会/261208_agent-desk_設計案.md` にある。

decision-inbox と `dev:orchestrator-mode` は変えない。
連絡は別の SQLite（`~/.local/state/agent-desk/desk.sqlite3`）の events に1行で書く。

## 役割と流れ

- front：利用者と話す。依頼は `agent-desk ask` で原文のまま渡す。作業とファイル編集は hook が止める。
- orchestrator：最初の `ask` で起きる。`agent-desk spawn` で worker を起こし、続きは `agent-desk tell` で同じ worker に頼む。結果を確かめて `delivered` を書く。
- worker：作業して、`agent-desk report` で節目を書く。他のスレッドへの送信は hook が止める。

front へは通知を送らない。利用者が話しかけたとき、hook が増えた events と未解決のものを渡す。
`blocked`・`failed`・`delivered` のときだけ、起こし文「·」で front を起こす。
利用者が5分以内に話していれば起こさない。jobd の `agent-desk:tick` が毎分判定し直し、5分たってもまだ渡していなければ起こす。

## worker の片付け

jobd の `agent-desk:tick` が10分ごとに worker を見る。

- worker が done を書き、その後に orchestrator が delivered を書き、30分動きが無く、スレッドが実行中でなければ、その worker を閉じる。
- blocked・failed のまま2時間動きの無い worker は、続けるかを orchestrator に1回だけ聞く。
- 閉じた worker は、orchestrator に `[agent-desk] cleanup` で archive を頼む。t3 CLI に archive が無いため、orchestrator が `t3_thread_organize` で片付けて `agent-desk archived` を書く。片付けが済まなければ6時間後にもう一度頼む。
- 閉じた worker の blocked は、未解決として front に渡さない。閉じた worker が report を書くと、閉じた状態を戻す。

## 使い方

1. T3 Code で新しいスレッドを作り、`agent-desk front` とだけ送る。
2. そのスレッドに、普段 orchestrator に頼む作業を頼む。

## 外し方

`~/.claude/settings.json` の hooks から、`agent-desk/bin/agent-desk hook` を含む3件を消す。
`~/.local/bin/agent-desk` のリンクを消す。
jobd の `agent-desk:tick` を止める。

## テスト

```
python3 -m unittest tests/test_agent_desk.py
```

## 環境変数

| 名前 | 既定 | 内容 |
|---|---|---|
| `AGENT_DESK_DB` | `~/.local/state/agent-desk/desk.sqlite3` | SQLite の場所 |
| `AGENT_DESK_T3_START_ARGS` | `--provider claudeAgent --model claude-opus-5-5` | orchestrator・worker を起こすときの `t3 thread start` の引数 |
| `AGENT_DESK_QUIET_SECONDS` | `300` | 利用者が話してから front を起こさない秒数 |
| `AGENT_DESK_CLEANUP_INTERVAL_SECONDS` | `600` | worker の片付けを判定する間隔 |
| `AGENT_DESK_CLEANUP_IDLE_SECONDS` | `1800` | delivered 済みの worker を閉じるまでの、最後の event からの秒数 |
| `AGENT_DESK_STALE_BLOCKED_SECONDS` | `7200` | blocked・failed の worker について orchestrator に聞くまでの秒数 |
