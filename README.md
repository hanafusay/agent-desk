# agent-desk（試行版）

利用者が読むのを「front（会話担当）との会話」と「判断ボード」だけにする仕組みの試行版。
設計は assistant の `context/個人/判断会/261208_agent-desk_設計案.md` にある。

decision-inbox と `dev:orchestrator-mode` は変えない。
連絡は別の SQLite（`~/.local/state/agent-desk/desk.sqlite3`）の events に1行で書く。

## 役割と流れ

- front：利用者と話す。依頼は `agent-desk ask` で原文のまま渡す。作業とファイル編集は hook が止める。
- orchestrator：最初の `ask` で起きる。`agent-desk spawn` で worker を起こし、結果を確かめて `delivered` を書く。
- worker：作業して、`agent-desk report` で節目を書く。他のスレッドへの送信は hook が止める。

front へは通知を送らない。利用者が話しかけたとき、hook が増えた events と未解決のものを渡す。
`blocked`・`failed`・`delivered` のときだけ、起こし文「·」で front を起こす。
利用者が5分以内に話していれば起こさない。jobd の `agent-desk:tick` が毎分判定し直し、5分たってもまだ渡していなければ起こす。

## 試し方

1. T3 Code で新しいスレッドを作り、`agent-desk front` とだけ送る。
2. そのスレッドに、普段 orchestrator に頼む作業を1件頼む。
3. 会話に届いた発言の数と、急ぎのときに front が起きたかを見る。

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
