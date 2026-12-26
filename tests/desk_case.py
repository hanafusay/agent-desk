import importlib.machinery
import importlib.util
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "agent-desk"
sys.path.insert(0, str(ROOT))

from app.delivery import DeliveryService  # noqa: E402
from app.server import DecisionInboxServer  # noqa: E402
from app.store import CardStore, compute_outbound_hash  # noqa: E402

FAKE_T3 = """#!/bin/sh
log="$FAKE_T3_LOG"
if [ "$2" = "show" ]; then
  for id; do :; done
  if [ -e "$log.down" ] || grep -qsx "$id" "$log.unreadable"; then exit 1
  elif grep -qsx "$id" "$log.waiting"; then echo '{"thread": {"activeRunId": "r1", "pendingRequestCount": 1}}'
  elif grep -qsx "$id" "$log.background"; then echo '{"thread": {"activeRunId": null, "pendingBackgroundTasks": [{}]}}'
  elif grep -qsx "$id" "$log.running"; then echo '{"thread": {"activeRunId": "r1"}}'
  elif [ -n "$FAKE_T3_SHOW_JSON" ]; then echo "$FAKE_T3_SHOW_JSON"
  elif [ -n "$FAKE_T3_BUSY" ]; then echo '{"thread": {"activeRunId": "r1"}}'
  else echo '{"thread": {"activeRunId": null}}'; fi
  exit 0
fi
if [ "$2" = "list" ]; then
  echo "$4" >> "$log.listed"
  if [ -e "$log.list" ]; then cat "$log.list"; exit 0; fi
  exit 1
fi
if [ "$2" = "configure" ]; then echo "$2 $3 $4 $5 $6 $7" >> "$log"; exit 0; fi
body=$(cat)
if [ "$2" = "start" ]; then
  if [ -e "$log.slowstart" ]; then sleep 2; fi
  if [ -e "$log.nostart" ]; then echo "起こせない" >&2; exit 1; fi
  echo "$@" >> "$log.args"
  n=$(grep -c '^start' "$log")
  printf 'start %s\\n' "$body" | tr '\\n' ' ' >> "$log"; echo >> "$log"
  if [ -e "$log.running" ]; then echo "t-$((n+1))" >> "$log.running"; fi
  echo "{\\"threadId\\": \\"t-$((n+1))\\"}"
else
  if [ -e "$log.nosend" ] || grep -qsx "$3" "$log.nosend-to"; then echo "送れない" >&2; exit 1; fi
  if [ -e "$log.slowsend" ]; then sleep 2; fi
  printf 'send %s %s\\n' "$3" "$body" | tr '\\n' ' ' >> "$log"; echo >> "$log"
fi
"""


ALLOW = {"decision": "allow"}
GOAL_PARTS = ("--done-when", "公開を確認できる", "--deadline", "2099-01-31",
              "--next-step", "下書きを見せる", "--next-step-at", "2099-01-10")


class DeskCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        fake = self.tmp / "t3"
        fake.write_text(FAKE_T3)
        fake.chmod(0o755)
        self.log = self.tmp / "t3.log"
        self.log.touch()
        # orchestrator の最初の行は入れているプラグインで変わるので、テスト用の Claude の設定を置く
        claude = self.tmp / "claude"
        plugin = claude / "plugins" / "dev"
        (plugin / "skills" / "orchestrator-mode").mkdir(parents=True)
        (plugin / "skills" / "orchestrator-mode" / "SKILL.md").touch()
        (claude / "plugins" / "installed_plugins.json").write_text(json.dumps(
            {"plugins": {"dev@example": [{"scope": "user", "installPath": str(plugin)}]}}))
        # 利用者の ~/.config/agent-desk を読まないよう、HOME もテスト用にする
        (self.tmp / "home").mkdir()
        self.env = {**os.environ, "HOME": str(self.tmp / "home"), "CLAUDE_CONFIG_DIR": str(claude), "AGENT_DESK_DB": str(self.tmp / "desk.sqlite3"),
                    "AGENT_DESK_T3": str(fake), "FAKE_T3_LOG": str(self.log),
                    "AGENT_DESK_CLEANUP_IDLE_SECONDS": "0", "AGENT_DESK_WORKER_LIMIT": "0",
                    "AGENT_DESK_STALE_BLOCKED_SECONDS": "0", "AGENT_DESK_CLEANUP_INTERVAL_SECONDS": "0",
                    # 本番の判断ボードに届かないよう、使わないポートを既定にする。判断のテストは start_board で差し替える
                    "DECISION_INBOX_URL": "http://127.0.0.1:9", "DECISION_INBOX_PUBLIC_URL": "",
                    "AGENT_DESK_T3_STATE_DB": str(self.tmp / "statev2.sqlite")}
        self.board = None

    def tearDown(self):
        if self.board:
            self.board.shutdown()
            self.board.delivery.shutdown()
            self.board.server_close()

    def start_board(self):
        """一時 DB・空きポートの判断ボード。返送は偽の t3 のログに書く。"""
        env = mock.patch.dict(os.environ, {"FAKE_T3_LOG": str(self.log), "DECISION_INBOX_QUIET": "1"})
        env.start()
        self.addCleanup(env.stop)
        store = CardStore(db_path=self.tmp / "board.sqlite3")
        delivery = DeliveryService(store, grace_seconds=0, delivery_mode="live", t3_bin=str(self.tmp / "t3"))
        self.board = DecisionInboxServer(("127.0.0.1", 0), store, delivery)
        threading.Thread(target=self.board.serve_forever, daemon=True).start()
        self.env["DECISION_INBOX_URL"] = f"http://127.0.0.1:{self.board.server_address[1]}"

    def seed_goal_without_parts(self, key, title):
        self.board.goals.upsert(key, {"title": title, "created_by": "orchestrator-test"})

    def board_call(self, method, key, action=None, payload=None):
        path = "/api/cards/" + urllib.parse.quote(key, safe="") + (f"/{action}" if action else "")
        return self.board_request(method, path, payload)

    def board_get(self, path):
        return self.board_request("GET", path)

    def board_request(self, method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.env["DECISION_INBOX_URL"] + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def put_card(self, key, **overrides):
        card = {"project": "架空プロダクトA", "title": "公開範囲を選ぶ", "context": "架空の資料の公開範囲を決める。",
                "recommendation": "社内だけに公開する。", "issues": [{"question": "誰に見せるか"}],
                "options": [{"id": "internal", "label": "社内だけ", "effect": "社内だけに公開する"},
                            {"id": "public", "label": "一般公開", "effect": "誰でも見られるようにする"}],
                "reply_to": {"kind": "t3", "thread_id": "t-1"}, "created_by": "orchestrator-test"}
        card.update(overrides)
        status, res = self.board_call("PUT", key, payload=card)
        self.assertIn(status, (200, 201), res)
        return res["card"]

    def wait_state(self, key, state):
        for _ in range(100):
            card = self.board_call("GET", key)[1]["card"]
            if card["state"] == state:
                return card
            time.sleep(0.05)
        self.fail(f"{key} が {state} にならない: {card['state']}")

    def replies(self, key):
        return [s for s in self.sends() if s.startswith(f"send t-1 [decision-inbox] key={key}")]

    def decision_open(self, key="c1", **card):
        """ボードにカードを出し、orchestrator が needs_decision を書き、起こされた front が題とリンクを受け取った状態にする。"""
        self.start_board()
        self.open_desk()
        self.put_card(key, **card)
        self.run_cli("t-1", "report", "needs_decision", "公開範囲を選ぶ", "--card", key)
        return self.hook("front", "user-prompt", {"prompt": "·"})["additionalContext"]

    def run_cli(self, thread, *args, stdin=None, check=True, via_hook=True):
        env = {**self.env, "T3CODE_THREAD_ID": thread}
        if args[0] in ("cycle", "goal-review"):
            del env["T3CODE_THREAD_ID"]
        if via_hook and args[0] not in ("hook", "tick"):
            # 本物と同じく、Bash ツールの前に pre-tool hook が呼び出しを記録する
            payload = {"tool_name": "Bash", "tool_input": {"command": "agent-desk " + shlex.join(args)}}
            subprocess.run([sys.executable, str(BIN), "hook", "pre-tool"], input=json.dumps(payload),
                           text=True, capture_output=True, env=env)
        p = subprocess.run([sys.executable, str(BIN), *args], input=stdin, text=True,
                           capture_output=True, env=env)
        if check and p.returncode != 0:
            self.fail(p.stderr)
        return p

    def hook(self, thread, event, payload):
        out = self.run_cli(thread, "hook", event, stdin=json.dumps(payload)).stdout
        return json.loads(out)["hookSpecificOutput"] if out.strip() else None

    def sends(self):
        return [l.rstrip() for l in self.log.read_text().splitlines() if l.startswith("send")]

    def open_desk(self, cwd="/tmp"):
        out = self.hook("front", "user-prompt", {"prompt": "agent-desk front", "cwd": str(cwd)})
        self.assertIn("front として登録", out["additionalContext"])
        self.run_cli("front", "ask", "請求書の一覧を作って")
        # 偽の t3 は最初の start に t-1 を返す
        self.run_cli("t-1", "spawn", "エンジニア1", "一覧を作る")  # t-2

    def start_args(self):
        return Path(str(self.log) + ".args").read_text().splitlines()

    def git_repo(self, name, parent=None):
        repo = (parent or self.tmp) / name
        repo.mkdir()
        for cmd in (["init", "-q"], ["remote", "add", "origin", f"git@github.com:example-org/{name}.git"],
                    ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "i"]):
            subprocess.run(["git", "-C", str(repo), *cmd], check=True)
        return repo

    def spawn(self, name, task, *args, check=True):
        return self.run_cli("t-1", "spawn", name, task, *args, check=check)

    def assert_spawn_refused(self, name, task, *args, mentions):
        p = self.spawn(name, task, *args, check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(f"別のリポジトリがある: {mentions}", p.stderr)
        self.assertIn(f"worker {name} はこの desk にいない", self.run_cli("t-1", "tell", name, "続き", check=False).stderr)

    def assert_started_in(self, project):
        self.assertIn(f"--json {project} -", self.start_args()[-1])

    def cleanup_sends(self):
        return [s for s in self.sends() if s.startswith("send t-1 [agent-desk] cleanup")]

    def show(self, **thread):
        self.env["FAKE_T3_SHOW_JSON"] = json.dumps({"thread": {"activeRunId": None, **thread}})

    def sends_to(self, thread):
        return [s.removeprefix(f"send {thread} ") for s in self.sends() if s.startswith(f"send {thread} ")]

    def codex_hook(self, native_id, event, payload):
        env = {k: v for k, v in self.env.items() if k != "T3CODE_THREAD_ID"}
        p = subprocess.run([sys.executable, str(BIN), "hook", event], text=True, capture_output=True, env=env,
                           input=json.dumps({**payload, "session_id": native_id}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else None

    def map_codex_threads(self, mapping, provider="codex"):
        conn = sqlite3.connect(self.env["AGENT_DESK_T3_STATE_DB"])
        conn.execute("CREATE TABLE IF NOT EXISTS orchestration_v2_projection_provider_threads (provider_thread_id TEXT PRIMARY KEY,"
                     " thread_id TEXT, provider TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
        conn.executemany("INSERT INTO orchestration_v2_projection_provider_threads VALUES(?,?,?,?,?)",
                         [(f"pt-{provider}-{native}", thread, provider, "2026-12-10T00:00:00Z",
                           json.dumps({"nativeThreadRef": {"driver": provider, "nativeId": native}}))
                          for native, thread in mapping.items()])
        conn.commit()
        conn.close()

    def agy_hook(self, native_id, event, payload, thread_id=None):
        env = {k: v for k, v in self.env.items() if k != "T3CODE_THREAD_ID"}
        if thread_id is not None:
            env["T3CODE_THREAD_ID"] = thread_id
        p = subprocess.run([sys.executable, str(BIN), "hook", event, "--format", "antigravity"],
                           text=True, capture_output=True, env=env,
                           input=json.dumps({**payload, "conversationId": native_id}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)
