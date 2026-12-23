from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from app.delivery import DeliveryService
from app.server import DecisionInboxServer
from app.store import CardStore

ROOT = Path(__file__).resolve().parent.parent
TIMESTAMP = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"

# static/api.js を node で読み込み、fetch を差し替えて api() と requireList() を確かめる
NODE_SCRIPT = r"""
const assert = require("node:assert/strict");
const { api, requireList } = require(process.argv[1]);

function respond(status, text) {
  return async () => ({
    ok: status >= 200 && status < 300,
    status,
    json: async () => JSON.parse(text),
  });
}

(async () => {
  // 200 でも本文を JSON として読めなければ失敗にする（空の結果にしない）
  await assert.rejects(api("GET", "/api/cards", undefined, respond(200, "<html>busy</html>")), /応答を読めませんでした（HTTP 200）/);
  await assert.rejects(api("GET", "/api/cards", undefined, respond(200, "")), /応答を読めませんでした/);
  await assert.rejects(api("GET", "/api/cards", undefined, respond(200, "null")), /応答を読めませんでした/);

  // 接続が切れたときは fetch の失敗をそのまま返す
  const down = async () => { throw new TypeError("Failed to fetch"); };
  await assert.rejects(api("GET", "/api/cards", undefined, down), /Failed to fetch/);

  // 失敗の応答は、本文を読めなくても HTTP の状態で失敗にする
  await assert.rejects(api("GET", "/api/cards", undefined, respond(502, "Bad Gateway")), /HTTP 502/);
  await assert.rejects(api("POST", "/api/cards/x/decide", {}, respond(409, '{"message":"conflict"}')), /conflict/);

  await assert.rejects(api("GET", "/api/items/9", undefined, respond(404, '{"error":"not_found"}')), { status: 404 });

  const timedOut = async (_path, opts) => {
    assert.ok(opts.signal instanceof AbortSignal);
    throw new DOMException("The operation timed out", "TimeoutError");
  };
  await assert.rejects(api("GET", "/api/board", undefined, timedOut), /応答がありません/);

  // 正常な応答はそのまま返す
  const data = await api("GET", "/api/cards", undefined, respond(200, '{"cards":[{"key":"a"}],"count":1}'));
  assert.deepEqual(requireList(data, "cards"), [{ key: "a" }]);

  // 一覧の配列が無い応答は失敗にする
  assert.throws(() => requireList({}, "cards"), /cards の一覧がありません/);
  assert.throws(() => requireList({ goals: null }, "goals"), /goals の一覧がありません/);
  console.log("ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


@unittest.skipUnless(shutil.which("node"), "node が無い")
class ApiClientTest(unittest.TestCase):
    def test_unreadable_response_is_an_error_not_an_empty_list(self) -> None:
        p = subprocess.run(
            ["node", "-e", NODE_SCRIPT, str(ROOT / "static" / "api.js")],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "ok")


class AccessLogTest(unittest.TestCase):
    def test_access_log_line_starts_with_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"DECISION_INBOX_QUIET": "0"}):
            store = CardStore(db_path=Path(tmp) / "inbox.db")
            delivery = DeliveryService(store, grace_seconds=0.1, delivery_mode="mock")
            server = DecisionInboxServer(("127.0.0.1", 0), store, delivery)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(buf):
                    thread.start()
                    port = server.server_address[1]
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as res:
                        res.read()
                    server.shutdown()
                    thread.join(timeout=5)
            finally:
                delivery.shutdown()
                server.server_close()
        lines = [line for line in buf.getvalue().splitlines() if "/api/health" in line]
        self.assertEqual(len(lines), 1, buf.getvalue())
        self.assertRegex(lines[0], rf"^{TIMESTAMP} \[decision-inbox\] 127\.0\.0\.1 - \"GET /api/health HTTP/1\.1\" 200")

    def test_slow_request_is_logged_with_elapsed_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch("app.server.SLOW_REQUEST_SECONDS", 0.0):
            store = CardStore(db_path=Path(tmp) / "inbox.db")
            delivery = DeliveryService(store, grace_seconds=0.1, delivery_mode="mock")
            server = DecisionInboxServer(("127.0.0.1", 0), store, delivery)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(buf):
                    thread.start()
                    port = server.server_address[1]
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/goals", timeout=5) as res:
                        res.read()
                    server.shutdown()
                    thread.join(timeout=5)
            finally:
                delivery.shutdown()
                server.server_close()
        self.assertRegex(buf.getvalue(), rf"{TIMESTAMP} \[decision-inbox\] slow request \d+\.\d\ds - 'GET /api/goals HTTP/1\.1'")


class StackDumpTest(unittest.TestCase):
    def test_sigusr1_writes_all_thread_stacks_without_stopping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "HOST": "127.0.0.1", "PORT": "0", "DECISION_INBOX_DB": str(Path(tmp) / "inbox.db"),
                   "DECISION_INBOX_DELIVERY_MODE": "mock"}
            env.pop("DECISION_INBOX_ISSUE_HOOK", None)
            err_path = Path(tmp) / "stderr.log"
            with err_path.open("w") as err:
                proc = subprocess.Popen([sys.executable, str(ROOT / "serve.py")], env=env, stderr=err)
            try:
                deadline = time.monotonic() + 10
                while "listening on" not in err_path.read_text() and time.monotonic() < deadline:
                    time.sleep(0.1)
                proc.send_signal(signal.SIGUSR1)
                while "serve_forever" not in err_path.read_text() and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertIsNone(proc.poll())
            finally:
                proc.terminate()
                proc.wait(timeout=10)
            self.assertIn("serve_forever", err_path.read_text())


if __name__ == "__main__":
    unittest.main()
