import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import GOAL_PARTS, DeskCase  # noqa: E402


class ProjectGoalTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.start_board()
        self.open_desk()
        self.app_a = self.git_repo("app-a")
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(self.app_a), "--adopt", "エンジニア1")
        self.seed_goal_without_parts("shared", "全体の目的")
        self.run_cli("t-1", "goal", "put", "shared", "全体の目的")
        self.run_cli("proj", "goal", "put", "own", "app-a の目的", *GOAL_PARTS)

    def goal(self, key: str) -> dict:
        return self.board.goals.get(key)

    def reply_thread(self, key: str) -> str:
        return self.goal(key)["reply_to"]["thread_id"]

    def goals_in_hook(self, thread: str) -> str:
        return self.hook(thread, "user-prompt", {"prompt": "x"})["additionalContext"].split("active のゴール")[1]

    def refused(self, thread: str, *args: str) -> str:
        p = self.run_cli(thread, *args, check=False)
        self.assertNotEqual(p.returncode, 0, args)
        return p.stderr

    def finish_first_step(self, key):
        step = self.board.goals.steps_of([key])[key][0]
        self.run_cli("proj", "goal", "step", "done", key, str(step["id"]), "実物で確かめた")

    def test_project_creates_advances_and_closes_its_own_goal(self) -> None:
        self.assertEqual(self.reply_thread("own"), "proj")
        self.run_cli("proj", "goal", "put", "own", "app-a の目的を直した", *GOAL_PARTS)
        self.run_cli("proj", "goal", "progress", "own", "公開を頼んだ")
        self.run_cli("proj", "goal", "next-check", "own", "2099-01-01")
        self.put_card("c1", reply_to={"kind": "t3", "thread_id": "proj"})
        self.run_cli("proj", "goal", "link", "own", "c1")
        self.assertEqual((self.goal("own")["done_when"], self.goal("own")["card_keys"]), ("公開を確認できる", ["c1"]))
        self.finish_first_step("own")
        self.run_cli("proj", "goal", "complete", "own", "--reason", "公開を画面で確かめた")
        self.assertEqual(self.goal("own")["status"], "completed")

    def test_project_cannot_write_the_goals_of_others(self) -> None:
        before = self.goal("shared")
        for command in (["put", "shared", "奪う"], ["progress", "shared", "x"], ["next-check", "shared", "2099-01-01"],
                        ["complete", "shared", "--reason", "x"], ["cancel", "shared", "--reason", "x"]):
            self.assertIn("orchestrator の担当", self.refused("proj", "goal", *command))
        self.assertIn("orchestrator だけ", self.refused("proj", "goal", "assign", "own", "orchestrator"))
        self.assertEqual(self.goal("shared"), before)
        for thread in ("front", "t-2"):
            self.assertIn("ゴールを書けるのは", self.refused(thread, "goal", "progress", "own", "x"))

    def test_project_cannot_take_a_card_from_the_goal_of_others(self) -> None:
        self.put_card("c1")
        self.run_cli("t-1", "goal", "link", "shared", "c1")
        self.assertIn("orchestrator の担当", self.refused("proj", "goal", "link", "own", "c1", "--move"))
        self.assertEqual(self.goal("shared")["card_keys"], ["c1"])

    def test_hook_gives_each_project_only_its_own_goals(self) -> None:
        own = self.goals_in_hook("proj")
        self.assertIn("[goal own]", own)
        self.assertNotIn("[goal shared]", own)
        for thread in ("t-1", "front"):
            text = self.goals_in_hook(thread)
            self.assertIn("[goal own]（担当 app-a）", text)
            self.assertIn("[goal shared]\n", text + "\n")
        self.assertNotIn("active のゴール", self.hook("t-2", "user-prompt", {"prompt": "x"})["additionalContext"])

    def test_orchestrator_put_keeps_the_owner_and_assign_moves_it(self) -> None:
        self.seed_goal_without_parts("own", "app-a の目的")
        self.run_cli("t-1", "goal", "put", "own", "app-a の目的", "--deadline", "2099-01-01")
        self.assertEqual(self.reply_thread("own"), "proj")
        self.run_cli("t-1", "goal", "assign", "shared", "app-a")
        self.assertEqual((self.reply_thread("shared"), self.goal("shared")["title"]), ("proj", "全体の目的"))
        self.run_cli("proj", "goal", "progress", "shared", "引き継いだ")
        self.run_cli("t-1", "goal", "assign", "shared", "orchestrator")
        self.assertEqual(self.reply_thread("shared"), "t-1")
        self.assertIn("登録されていない", self.refused("t-1", "goal", "assign", "shared", "app-z"))
        self.assertIn("無い", self.refused("t-1", "goal", "assign", "missing", "app-a"))

    def test_goals_follow_the_project_thread_and_return_when_it_is_removed(self) -> None:
        self.run_cli("t-1", "project", "add", "app-a", "proj-2")
        self.assertEqual((self.reply_thread("own"), self.reply_thread("shared")), ("proj-2", "t-1"))
        self.run_cli("proj-2", "goal", "progress", "own", "続けた")
        self.run_cli("t-1", "project", "remove", "app-a")
        self.assertEqual(self.reply_thread("own"), "t-1")

    def test_owner_survives_a_thread_change_while_the_board_is_down(self) -> None:
        board, self.env["DECISION_INBOX_URL"] = self.env["DECISION_INBOX_URL"], "http://127.0.0.1:9"
        self.assertIn("- own:", self.run_cli("t-1", "project", "add", "app-a", "proj-2").stderr)
        self.env["DECISION_INBOX_URL"] = board
        self.assertIn("[goal own]", self.goals_in_hook("proj-2"))
        self.run_cli("proj-2", "goal", "put", "own", "app-a の目的", *GOAL_PARTS)
        self.assertEqual(self.reply_thread("own"), "proj-2")

    def test_goal_review_goes_to_each_owner(self) -> None:
        self.run_cli("x", "goal-review")
        to_project = [s for s in self.sends_to("proj") if "goal review" in s]
        to_orchestrator = [s for s in self.sends_to("t-1") if "goal review" in s]
        self.assertEqual((len(to_project), len(to_orchestrator)), (1, 1))

        def material(line: str) -> tuple[str, str]:
            event = line.split("(event ")[1].split(")")[0]
            return event, self.run_cli("t-1", "show", event).stdout

        event, body = material(to_project[0])
        self.assertIn("[goal own]", body)
        self.assertNotIn("[goal shared]", body)
        self.assertNotIn("[goal own]", material(to_orchestrator[0])[1])
        self.assertIn(f"--for {event}", to_project[0])
        self.run_cli("proj", "report", "done", "棚卸しを終えた", "--for", event)

    def test_answers_are_recorded_but_only_results_reach_the_orchestrator(self) -> None:
        self.run_cli("t-1", "tell", "app-a", "公開範囲を決めて")
        event = self.sends_to("proj")[-1].split("event ")[1].split("。")[0]
        self.put_card("c1", reply_to={"kind": "t3", "thread_id": "proj"})
        self.run_cli("proj", "report", "needs_decision", "公開範囲を選ぶ", "--card", "c1", "--for", event)
        self.run_cli("proj", "report", "decided", "社内だけ", "--card", "c1", "--for", event, "--body", "利用者の言葉: 社内だけで")
        self.assertFalse([s for s in self.sends_to("t-1") if "公開範囲を選ぶ" in s or "社内だけ" in s])
        decided = next(line for line in self.run_cli("t-1", "status").stdout.splitlines() if "decided: 社内だけ" in line)
        shown = self.run_cli("t-1", "show", decided.split("#")[1].split()[0]).stdout
        self.assertIn("利用者の言葉: 社内だけで", shown)
        self.run_cli("proj", "report", "done", "公開した", "--for", event)
        self.assertTrue([s for s in self.sends_to("t-1") if "done: 公開した" in s])

    def test_goal_review_falls_back_to_the_orchestrator(self) -> None:
        fake = self.tmp / "t3"
        fake.write_text(fake.read_text().replace("body=$(cat)", 'body=$(cat)\n[ "$2 $3" = "send proj" ] && exit 1', 1))
        self.run_cli("x", "goal-review")
        self.assertEqual(len([s for s in self.sends_to("t-1") if "goal review" in s]), 2)
        self.assertTrue([s for s in self.sends_to("t-1") if "app-a へ送れなかった分" in s])

    def test_card_key_is_compared_the_way_the_board_reads_it(self) -> None:
        self.put_card("c9")
        self.run_cli("t-1", "goal", "link", "shared", "c9")
        self.run_cli("proj", "goal", "put", "mine", "架空の目的", *GOAL_PARTS)
        self.assertIn("orchestrator の担当", self.run_cli("proj", "goal", "link", "mine", "c9 ", "--move", check=False).stderr)

    def test_creator_can_retry_when_only_the_response_was_lost(self) -> None:
        self.run_cli("proj", "goal", "put", "bad", "架空の目的", *GOAL_PARTS, "--deadline", "12/11",
                     check=False)
        self.seed_goal_without_parts("bad", "架空の目的")
        self.run_cli("t-1", "goal", "put", "bad", "架空の目的")
        self.assertIn("orchestrator の担当", self.run_cli("proj", "goal", "progress", "bad", "x", check=False).stderr)

        real = self.board.RequestHandlerClass

        class LosesResponse(real):
            def do_PUT(self):
                self.wfile = io.BytesIO()
                super().do_PUT()

        self.board.RequestHandlerClass = LosesResponse
        self.assertNotEqual(self.run_cli("proj", "goal", "put", "lost", "架空の目的", *GOAL_PARTS,
                                        check=False).returncode, 0)
        self.assertEqual(self.board.goals.get("lost")["status"], "active")
        self.board.RequestHandlerClass = real
        self.run_cli("proj", "goal", "put", "lost", "架空の目的", *GOAL_PARTS)
        self.finish_first_step("lost")
        self.run_cli("proj", "goal", "complete", "lost", "--reason", "実物で確かめた")

    def test_answered_card_without_request_is_reminded_until_decided(self) -> None:
        self.put_card("c1", reply_to={"kind": "t3", "thread_id": "proj"})
        self.run_cli("proj", "report", "needs_decision", "公開範囲を選ぶ", "--card", "c1", "--for", "0")
        self.board_call("POST", "c1", "decide", {"option": "internal"})
        self.wait_state("c1", "delivered")
        self.assertIn("[card c1]", self.run_cli("proj", "role").stdout.split("decided の無いカード")[1].split("dev-loop")[0])
        self.run_cli("x", "tick")
        self.assertTrue(any("報告の無いまま" in s and "[card c1]" in s for s in self.sends_to("proj")))
        self.run_cli("proj", "report", "decided", "社内だけ", "--card", "c1", "--for", "0")
        self.assertNotIn("[card c1]", self.run_cli("proj", "role").stdout.split("decided の無いカード")[1].split("dev-loop")[0])

    def test_request_is_reminded_when_the_answer_was_not_followed_up(self) -> None:
        self.run_cli("t-1", "tell", "app-a", "公開範囲を決めて")
        event = self.sends_to("proj")[-1].split("event ")[1].split("。")[0]
        self.put_card("c1", reply_to={"kind": "t3", "thread_id": "proj"})
        self.run_cli("proj", "report", "needs_decision", "公開範囲を選ぶ", "--card", "c1", "--for", event)

        def reminded() -> bool:
            self.run_cli("x", "tick")
            return any("報告の無いまま" in s for s in self.sends_to("proj"))

        self.assertFalse(reminded())
        self.board_call("POST", "c1", "decide", {"option": "internal"})
        self.wait_state("c1", "delivered")
        self.assertTrue(reminded())
