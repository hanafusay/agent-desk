from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from app.delivery import DeliveryService, format_reply_message
from app.server import DecisionInboxServer
from app.store import CardStore, compute_outbound_hash

_env = mock.patch.dict(os.environ)


def setUpModule() -> None:
    _env.start()
    for name in [n for n in os.environ if n.startswith("DECISION_INBOX_") or n == "T3_BIN"]:
        del os.environ[name]


def tearDownModule() -> None:
    _env.stop()


def sample_card(**overrides):
    base = {
        "project": "架空プロダクトA",
        "title": "定期リリースの再開方法",
        "context": "架空プロダクトAで停止中の定期リリースを再開するための判断です。",
        "recommendation": "修正PRを先に出し、12/10に再開する。原因が修正PRで解消するため。",
        "issues": [
            {
                "question": "再開日をいつにするか",
                "recommendation": "12/10に再開する",
                "sub_issues": ["修正PRの検証を12/9までに完了する", "関係者への事前周知は不要"],
            }
        ],
        "options": [
            {"id": "approve", "label": "推奨どおり", "effect": "修正PRを先行し12/10再開で進める"},
            {"id": "defer", "label": "再開日を改めて決める", "effect": "修正PRのみ進め、再開日は別途相談する"},
            {"id": "hold", "label": "保留", "effect": "作業を止めて次の指示を待つ"},
        ],
        "deadline": "2026-12-10",
        "priority": "high",
        "reply_to": {"kind": "t3", "thread_id": "mock-thread-001"},
        "created_by": "orchestrator-mock",
        "issue_id": "mock-issue-001",
        "issue_url": "https://issues.example.com/mock-issue-001",
    }
    base.update(overrides)
    return base


class DecisionInboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.sqlite3"
        self.store = CardStore(db_path=self.db_path)

        self.t3_calls: list[tuple[str, str]] = []
        self.issue_calls: list[str] = []
        self.fail_t3 = False
        self.fail_issue = False

        def mock_t3(thread_id: str, message: str) -> None:
            if self.fail_t3:
                raise RuntimeError("simulated t3 failure")
            self.t3_calls.append((thread_id, message))

        def mock_issue(issue_id: str) -> None:
            if self.fail_issue:
                raise RuntimeError("simulated issue hook failure")
            self.issue_calls.append(issue_id)

        self.delivery = DeliveryService(
            self.store,
            grace_seconds=0.25,
            delivery_mode="live",
            t3_sender=mock_t3,
            issue_updater=mock_issue,
        )
        self.server = DecisionInboxServer(("127.0.0.1", 0), self.store, self.delivery)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.delivery.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def request(self, method: str, path: str, body=None) -> tuple[int, dict]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json; charset=utf-8"} if data is not None else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_rejects_non_loopback_bind(self) -> None:
        with self.assertRaises(ValueError):
            DecisionInboxServer(("0.0.0.0", 0), self.store, self.delivery)

    def raw_request(self, method: str, path: str, headers: dict[str, str], body: bytes | None = None) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers)
            return conn.getresponse().status
        finally:
            conn.close()

    def test_rejects_foreign_host_header(self) -> None:
        self.assertEqual(self.raw_request("GET", "/api/cards", {"Host": "attacker.example"}), 403)
        self.assertEqual(self.raw_request("GET", "/api/cards", {"Host": f"localhost:{self.port}"}), 200)

    def test_rejects_cross_origin_writes(self) -> None:
        key = urllib.parse.quote("t3:mock:origin", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card())
        headers = {"Host": f"127.0.0.1:{self.port}", "Content-Type": "text/plain"}
        status = self.raw_request(
            "POST", f"/api/cards/{key}/withdraw", {**headers, "Origin": "https://attacker.example"}, b"{}"
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.store.get_card("t3:mock:origin")["state"], "open")
        other_port = {**headers, "Origin": "http://127.0.0.1:1"}
        self.assertEqual(self.raw_request("POST", f"/api/cards/{key}/withdraw", other_port, b"{}"), 403)
        same_origin = {**headers, "Origin": f"http://127.0.0.1:{self.port}"}
        self.assertEqual(self.raw_request("POST", f"/api/cards/{key}/withdraw", same_origin, b"{}"), 200)

    def test_extra_allowed_host_is_accepted(self) -> None:
        server = DecisionInboxServer(("127.0.0.1", 0), self.store, self.delivery, allowed_hosts=("Inbox.Example.TS.net",))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.request("GET", "/api/health", headers={"Host": "inbox.example.ts.net:443"})
            self.assertEqual(conn.getresponse().status, 200)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_put_validation_rejects_missing_required_fields(self) -> None:
        key = urllib.parse.quote("t3:mock:missing", safe="")
        status, res = self.request("PUT", f"/api/cards/{key}", {"project": "架空プロダクトA"})
        self.assertEqual(status, 400)
        self.assertEqual(res["error"], "validation_error")
        joined = " ".join(res["details"])
        self.assertIn("context", joined)
        self.assertIn("recommendation", joined)
        self.assertIn("issues", joined)
        self.assertIn("options", joined)
        self.assertIn("reply_to", joined)
        self.assertIn("created_by", joined)

    def test_put_rejects_sources_that_cannot_be_opened(self) -> None:
        for url in ("file:///Users/alice/report.html", "/Users/alice/report.html", "report.md"):
            with self.subTest(url=url):
                status, res = self.request("PUT", "/api/cards/local-source", sample_card(sources=[{"label": "資料", "url": url}]))
                self.assertEqual(status, 400)
                joined = " ".join(res["details"])
                self.assertIn("sources[0].url", joined)
                self.assertIn("media", joined)
        status, _ = self.request("PUT", "/api/cards/local-source", sample_card(sources=["/tmp/report.html"]))
        self.assertEqual(status, 400)
        status, res = self.request(
            "PUT", "/api/cards/web-source",
            sample_card(sources=["https://example.com/a", {"label": "b", "url": "http://example.com/b"}]),
        )
        self.assertEqual(status, 201, res)

    def test_put_rejects_local_paths_in_text(self) -> None:
        cases = [
            ("context", {"context": "結果は /Users/alice/out.html に置いた。"}),
            ("context", {"context": "結果は/Users/alice/out.html に置いた。"}),
            ("recommendation", {"recommendation": "file:///tmp/a.html を見て決める。"}),
            ("issues[0].sub_issues[0]", {"issues": [{"question": "どうするか", "sub_issues": ["`/private/var/x.log` を参照"]}]}),
            ("issues[0].sub_issues[0].detail", {"issues": [{"question": "どうするか", "sub_issues": [{"title": "t", "detail": "(/tmp/x.png)"}]}]}),
            ("options[0].effect", {"options": [{"id": "a", "label": "a", "effect": "/tmp/a を消す"}]}),
        ]
        for field, override in cases:
            with self.subTest(field=field):
                status, res = self.request("PUT", "/api/cards/local-text", sample_card(**override))
                self.assertEqual(status, 400)
                self.assertTrue(any(d.startswith(field + " ") for d in res["details"]), res["details"])

    def test_put_accepts_urls_and_commands_that_mention_tmp(self) -> None:
        card = sample_card(context="手順は https://example.com/tmp/guide にある。\n`ls tmp/` で確かめる。\nGET /users/42 が 500 を返す。")
        status, res = self.request("PUT", "/api/cards/url-text", card)
        self.assertEqual(status, 201, res)

    def test_put_upsert_and_list(self) -> None:
        key = urllib.parse.quote("t3:mock:card-1", safe="")
        status, res = self.request("PUT", f"/api/cards/{key}", sample_card())
        self.assertEqual(status, 201)
        self.assertTrue(res["created"])
        self.assertEqual(res["card"]["state"], "open")

        status2, res2 = self.request("PUT", f"/api/cards/{key}", sample_card(title="更新後タイトル"))
        self.assertEqual(status2, 200)
        self.assertFalse(res2["created"])
        self.assertEqual(res2["card"]["title"], "更新後タイトル")

        status3, ls = self.request("GET", "/api/cards?state=open,decided,failed")
        self.assertEqual(status3, 200)
        self.assertEqual(ls["count"], 1)

    def test_decide_grace_undo_cancels_delivery(self) -> None:
        key = urllib.parse.quote("t3:mock:undo-test", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card())

        status, res = self.request("POST", f"/api/cards/{key}/decide", {"option": "approve", "note": "急ぎ"})
        self.assertEqual(status, 200)
        self.assertEqual(res["card"]["state"], "decided")

        status_u, res_u = self.request("POST", f"/api/cards/{key}/undo", {})
        self.assertEqual(status_u, 200)
        self.assertEqual(res_u["card"]["state"], "open")

        time.sleep(0.4)
        self.assertEqual(len(self.t3_calls), 0)
        self.assertEqual(len(self.issue_calls), 0)

    def test_decide_delivers_t3_and_updates_issue(self) -> None:
        key_raw = "t3:mock:deliver-ok"
        key = urllib.parse.quote(key_raw, safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card())

        status, _ = self.request("POST", f"/api/cards/{key}/decide", {"option": "approve", "note": "12/10で進行"})
        self.assertEqual(status, 200)

        time.sleep(0.45)

        self.assertEqual(len(self.t3_calls), 1)
        thread_id, msg = self.t3_calls[0]
        self.assertEqual(thread_id, "mock-thread-001")
        self.assertIn(f"[decision-inbox] key={key_raw}", msg)
        self.assertIn("判断: 推奨どおり（option=approve）", msg)
        self.assertIn("補足: 12/10で進行", msg)

        self.assertEqual(self.issue_calls, ["mock-issue-001"])

        _, card_res = self.request("GET", f"/api/cards/{key}")
        self.assertEqual(card_res["card"]["state"], "delivered")
        self.assertEqual(card_res["card"]["issue_sync_status"], "ok")

    def test_t3_failure_leaves_failed_and_retry_succeeds(self) -> None:
        key = urllib.parse.quote("t3:mock:fail-retry", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card())

        self.fail_t3 = True
        self.request("POST", f"/api/cards/{key}/decide", {"option": "defer"})
        time.sleep(0.45)

        _, failed = self.request("GET", f"/api/cards/{key}")
        self.assertEqual(failed["card"]["state"], "failed")
        self.assertIn("simulated t3 failure", failed["card"]["last_error"])
        self.assertEqual(failed["card"]["retry_count"], 1)

        self.fail_t3 = False
        status_r, _ = self.request("POST", f"/api/cards/{key}/retry", {})
        self.assertEqual(status_r, 200)
        time.sleep(0.25)

        _, done = self.request("GET", f"/api/cards/{key}")
        self.assertEqual(done["card"]["state"], "delivered")
        self.assertEqual(len(self.t3_calls), 1)
        self.assertEqual(self.issue_calls, ["mock-issue-001"])

    def test_issue_hook_failure_retry_is_idempotent_for_t3(self) -> None:
        key = urllib.parse.quote("t3:mock:issue-retry", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card())

        self.fail_issue = True
        self.request("POST", f"/api/cards/{key}/decide", {"option": "approve"})
        time.sleep(0.45)

        _, failed = self.request("GET", f"/api/cards/{key}")
        self.assertEqual(failed["card"]["state"], "failed")
        self.assertTrue(failed["card"]["reply_delivered"])
        self.assertEqual(len(self.t3_calls), 1)
        self.assertEqual(len(self.issue_calls), 0)

        self.fail_issue = False
        self.request("POST", f"/api/cards/{key}/retry", {})
        time.sleep(0.25)

        _, done = self.request("GET", f"/api/cards/{key}")
        self.assertEqual(done["card"]["state"], "delivered")
        self.assertEqual(len(self.t3_calls), 1)
        self.assertEqual(self.issue_calls, ["mock-issue-001"])

    def test_outbound_requires_confirmed_hash(self) -> None:
        outbound = [{"channel": "Slack", "to": "#mock-channel", "body": "テスト文面です。"}]
        key = urllib.parse.quote("t3:mock:outbound", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card(outbound=outbound, issue_id=None))

        status_bad, _ = self.request("POST", f"/api/cards/{key}/decide", {"option": "approve"})
        self.assertEqual(status_bad, 400)

        expected_hash = compute_outbound_hash(outbound)
        status_ok, _ = self.request(
            "POST",
            f"/api/cards/{key}/decide",
            {"option": "approve", "confirmed_outbound_hash": expected_hash},
        )
        self.assertEqual(status_ok, 200)
        time.sleep(0.45)
        self.assertEqual(len(self.t3_calls), 1)
        self.assertIn(f"承認文案ハッシュ: {expected_hash}", self.t3_calls[0][1])

    def test_every_card_ends_with_other_option_once(self) -> None:
        key = urllib.parse.quote("t3:mock:other-list", safe="")
        _, created = self.request("PUT", f"/api/cards/{key}", sample_card())
        self.assertEqual(created["card"]["options"][-1]["id"], "__other__")

        self.request("PUT", f"/api/cards/{key}", sample_card(options=created["card"]["options"]))
        _, card = self.request("GET", f"/api/cards/{key}")
        ids = [o["id"] for o in card["card"]["options"]]
        self.assertEqual(ids, ["approve", "defer", "hold", "__other__"])

    def test_other_requires_note(self) -> None:
        key = urllib.parse.quote("t3:mock:other-empty", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card())
        for note in ("", "   "):
            status, res = self.request("POST", f"/api/cards/{key}/decide", {"option": "__other__", "note": note})
            self.assertEqual(status, 400)
            self.assertIn("補足", " ".join(res["details"]))
        _, card = self.request("GET", f"/api/cards/{key}")
        self.assertEqual(card["card"]["state"], "open")

    def test_other_with_note_delivers_note(self) -> None:
        key = urllib.parse.quote("t3:mock:other-ok", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card())
        status, res = self.request(
            "POST", f"/api/cards/{key}/decide", {"option": "__other__", "note": "来週の定例で決める"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["card"]["state"], "decided")
        time.sleep(0.45)
        self.assertEqual(len(self.t3_calls), 1)
        self.assertIn("option=__other__", self.t3_calls[0][1])
        self.assertIn("補足: 来週の定例で決める", self.t3_calls[0][1])

    def test_other_on_outbound_card_still_requires_hash(self) -> None:
        outbound = [{"channel": "Slack", "to": "#mock-channel", "body": "テスト文面です。"}]
        key = urllib.parse.quote("t3:mock:other-outbound", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card(outbound=outbound))
        status_bad, _ = self.request("POST", f"/api/cards/{key}/decide", {"option": "__other__", "note": "直して送る"})
        self.assertEqual(status_bad, 400)
        status_ok, _ = self.request(
            "POST",
            f"/api/cards/{key}/decide",
            {"option": "__other__", "note": "直して送る", "confirmed_outbound_hash": compute_outbound_hash(outbound)},
        )
        self.assertEqual(status_ok, 200)

    def test_card_stored_before_other_option_accepts_other(self) -> None:
        key_raw = "t3:mock:legacy-row"
        self.store.upsert_card(key_raw, sample_card())
        with self.store._connect() as conn:
            stored = json.loads(
                conn.execute("SELECT options_json FROM cards WHERE key = ?", (key_raw,)).fetchone()[0]
            )
        self.assertNotIn("__other__", [o["id"] for o in stored])
        card = self.store.decide_card(key_raw, "__other__", note="別案で進める")
        self.assertEqual(card["decision_note"], "別案で進める")

    def test_withdraw_moves_card_out_of_active_list(self) -> None:
        key = urllib.parse.quote("t3:mock:withdraw", safe="")
        self.request("PUT", f"/api/cards/{key}", sample_card())
        status, res = self.request("POST", f"/api/cards/{key}/withdraw", {})
        self.assertEqual(status, 200)
        self.assertEqual(res["card"]["state"], "withdrawn")

        _, active = self.request("GET", "/api/cards?state=open,decided,failed")
        self.assertEqual(active["count"], 0)


class IssueHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmpdir.name)
        self.store = CardStore(db_path=self.dir / "test.sqlite3")
        self.reply_path = self.dir / "reply.json"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def write_hook(self, body: str) -> Path:
        hook = self.dir / "hook.sh"
        hook.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        hook.chmod(0o755)
        return hook

    def decide(self, delivery: DeliveryService) -> dict:
        card = sample_card(reply_to={"kind": "file", "path": str(self.reply_path)})
        self.store.upsert_card("file:hook", card)
        self.store.decide_card("file:hook", "approve", grace_seconds=0)
        return delivery.deliver_now("file:hook")

    def test_hook_receives_issue_id_after_reply(self) -> None:
        args_path = self.dir / "args.txt"
        hook = self.write_hook(f'printf "%s\\n" "$@" > "{args_path}"')
        delivery = DeliveryService(self.store, grace_seconds=0, delivery_mode="live", issue_hook=str(hook))
        card = self.decide(delivery)
        self.assertEqual(card["state"], "delivered")
        self.assertEqual(card["issue_sync_status"], "ok")
        self.assertEqual(args_path.read_text(encoding="utf-8"), "mock-issue-001\n")
        self.assertEqual(json.loads(self.reply_path.read_text(encoding="utf-8"))["option"], "approve")

    def test_hook_failure_keeps_reply_and_reports_label(self) -> None:
        hook = self.write_hook('echo "tracker down" >&2; exit 3')
        delivery = DeliveryService(
            self.store, grace_seconds=0, delivery_mode="live", issue_hook=str(hook), issue_label="Tracker"
        )
        card = self.decide(delivery)
        self.assertEqual(card["state"], "failed")
        self.assertTrue(card["reply_delivered"])
        self.assertEqual(card["issue_sync_status"], "failed")
        self.assertIn("Tracker", card["last_error"])
        self.assertIn("tracker down", card["last_error"])

    def test_without_hook_issue_sync_is_skipped(self) -> None:
        delivery = DeliveryService(self.store, grace_seconds=0, delivery_mode="live")
        card = self.decide(delivery)
        self.assertEqual(card["state"], "delivered")
        self.assertEqual(card["issue_sync_status"], "skipped")

    def test_health_reports_issue_label(self) -> None:
        delivery = DeliveryService(self.store, grace_seconds=0, delivery_mode="live", issue_label="Tracker")
        server = DecisionInboxServer(("127.0.0.1", 0), self.store, delivery)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/api/health"
            with urllib.request.urlopen(url, timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(health["issue_label"], "Tracker")
        self.assertFalse(health["issue_hook"])


if __name__ == "__main__":
    unittest.main()
