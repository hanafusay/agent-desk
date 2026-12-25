import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import DeskCase  # noqa: E402

FAKE_INTAKE = """import pathlib, sys
if sys.argv[1] == "list":
    print(pathlib.Path(__file__).with_name("ledger.jsonl").read_text())
"""


class ProjectIntakeTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.ledger = self.tmp / "ledger.jsonl"
        self.ledger.write_text("")
        (self.tmp / "intake.py").write_text(FAKE_INTAKE)
        self.env["AGENT_DESK_INTAKE_SCRIPT"] = str(self.tmp / "intake.py")
        self.path = str(self.git_repo("app-a"))
        self.open_desk()

    def register(self, name: str, thread: str, *args: str) -> None:
        self.run_cli("t-1", "project", "add", name, thread, "--path", self.path, *args)

    def arrive_event_ids(self, *titles: str) -> list[str]:
        with self.ledger.open("a") as f:
            for title in titles:
                f.write(json.dumps({"key": title, "source": "mail", "title": title}) + "\n")
        self.run_cli("x", "intake")
        line = next(s for s in reversed(self.sends()) if "受付から" in s)
        return line.split("(event ")[1].split(")")[0].split(", ")

    def open_requests(self, thread: str = "proj") -> str:
        return self.run_cli(thread, "role").stdout.split("進行中の依頼:")[1].split("配下の worker")[0]

    def test_requests_go_to_the_project_that_takes_intake(self) -> None:
        self.register("app-a", "proj", "--intake")
        self.arrive_event_ids("見積もりの確認")
        self.assertTrue(any("受付から 1 件" in s for s in self.sends_to("proj")))
        self.assertFalse([s for s in self.sends_to("t-1") if "intake" in s])
        self.assertIn("見積もりの確認", self.open_requests())

    def test_requests_go_to_the_orchestrator_without_a_receiver(self) -> None:
        self.register("app-a", "proj")
        self.arrive_event_ids("見積もりの確認")
        self.assertTrue(any("受付から 1 件" in s for s in self.sends_to("t-1")))
        self.assertFalse([s for s in self.sends_to("proj") if "intake" in s])
        self.register("app-a", "proj", "--intake")
        self.run_cli("t-1", "project", "remove", "app-a")
        self.arrive_event_ids("会議室の予約")
        self.assertEqual(len([s for s in self.sends_to("t-1") if "受付から 1 件" in s]), 2)

    def test_receiver_closes_requests_with_one_report_or_silently(self) -> None:
        self.register("app-a", "proj", "--intake")
        first, second, skipped, last = self.arrive_event_ids("件1", "件2", "件3", "件4")
        self.run_cli("proj", "report", "done", "2件に答えた", "--answers", first, "--answers", second)
        self.assertTrue(any("2件に答えた" in s for s in self.sends_to("t-1")))
        self.run_cli("proj", "answered", skipped)
        self.assertFalse([s for s in self.sends_to("t-1") if "件3" in s])
        self.assertEqual([t for t in ("件1", "件2", "件3", "件4") if t in self.open_requests()], ["件4"])
        self.assertIn("done にだけ", self.run_cli("proj", "report", "blocked", "x", "--answers", last, check=False).stderr)

    def test_answers_leave_an_unrelated_blocked_report_open(self) -> None:
        self.register("app-a", "proj", "--intake")
        event, = self.arrive_event_ids("件1")
        self.run_cli("proj", "report", "blocked", "検証環境が空かない", "--for", "0")
        self.run_cli("proj", "report", "done", "答えた", "--answers", event)
        unresolved = self.run_cli("t-1", "status").stdout.split("最近の events")[0]
        self.assertIn("検証環境が空かない", unresolved)

    def test_previous_receiver_keeps_the_guide_until_it_has_answered(self) -> None:
        self.register("app-a", "proj", "--intake")
        event, = self.arrive_event_ids("件1")
        self.register("app-a", "proj", "--no-intake")
        self.assertIn("受付の台帳", self.run_cli("proj", "role").stdout)
        self.run_cli("proj", "answered", event)
        self.assertNotIn("受付の台帳", self.run_cli("proj", "role").stdout)

    def test_receiver_cannot_silently_close_a_request_from_the_orchestrator(self) -> None:
        self.register("app-a", "proj", "--intake")
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        event = self.sends_to("proj")[-1].split("event ")[1].split("。")[0]
        self.assertIn("report done --for", self.run_cli("proj", "answered", event, check=False).stderr)
        self.assertIn("一覧を直す", self.open_requests())
        for command in (("answered", event), ("report", "done", "x", "--answers", event)):
            self.assertNotEqual(self.run_cli("t-2", *command, check=False).returncode, 0)

    def test_unanswered_intake_is_reminded_to_the_receiver(self) -> None:
        self.register("app-a", "proj", "--intake")
        self.arrive_event_ids("見積もりの確認")
        self.run_cli("x", "tick")
        self.assertTrue(any("報告の無いまま" in s and "見積もりの確認" in s for s in self.sends_to("proj")))
        self.assertFalse([s for s in self.sends_to("t-1") if "見積もりの確認" in s])

    def test_omitting_the_intake_option_keeps_the_receiver(self) -> None:
        self.register("app-a", "proj", "--intake")
        self.register("app-a", "proj")
        self.arrive_event_ids("件1")
        self.assertIn("件1", self.open_requests())

    def test_only_the_receiver_reads_the_intake_guide(self) -> None:
        guide = "受付の台帳"
        self.register("app-a", "proj")
        self.assertIn(guide, self.run_cli("t-1", "role").stdout)
        self.assertNotIn(guide, self.run_cli("proj", "role").stdout)
        self.register("app-a", "proj", "--intake")
        self.assertIn(guide, self.run_cli("proj", "role").stdout)
        self.assertNotIn(guide, self.run_cli("t-1", "role").stdout)
        self.register("app-b", "proj-b", "--intake")
        self.assertNotIn(guide, self.run_cli("proj", "role").stdout)
        self.register("app-b", "proj-b", "--no-intake")
        self.assertIn(guide, self.run_cli("t-1", "role").stdout)

    def test_failed_delivery_falls_back_to_the_orchestrator(self) -> None:
        self.register("app-a", "proj", "--intake")
        fake = self.tmp / "t3"
        fake.write_text(fake.read_text().replace("body=$(cat)", 'body=$(cat)\n[ "$2 $3" = "send proj" ] && exit 1', 1))
        self.arrive_event_ids("見積もりの確認")
        self.assertTrue(any("受付から 1 件" in s and "app-a のスレッドへ送れなかった" in s for s in self.sends_to("t-1")))
        self.assertNotIn("見積もりの確認", self.open_requests())
        self.assertIn("受付の台帳", self.run_cli("t-1", "role").stdout)

    def test_receiver_can_run_the_ledger_script_named_in_the_notice(self) -> None:
        self.register("app-a", "proj", "--intake")
        self.arrive_event_ids("件1")
        notice, = [s for s in self.sends_to("proj") if "台帳のスクリプト: " in s]
        script = notice.split("台帳のスクリプト: ")[1].split()[0]
        self.assertEqual(script, str(self.tmp / "intake.py"))
        self.assertIsNone(self.hook("proj", "pre-tool", {"tool_name": "Bash", "tool_input": {
            "command": f"python3 {script} set 件1 --state skipped"}}))
