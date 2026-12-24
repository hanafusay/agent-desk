import unittest

from desk_case import DeskCase


def linked(name, thread):
    return f"[{name}](t3-thread://v2/env-1/{thread})"


class AssigneeTest(DeskCase):
    def setUp(self):
        super().setUp()
        (self.tmp / "environment-id").write_text("env-1\n")

    def front_text(self):
        return self.hook("front", "user-prompt", {"prompt": "どう？"})["additionalContext"]

    def line_of(self, text, summary):
        return next(l for l in text.splitlines() if summary in l)

    def test_worker_report_links_the_worker_even_after_it_is_closed(self):
        self.open_desk()
        self.run_cli("t-2", "report", "done", "一覧ができた")
        self.run_cli("t-1", "close", "エンジニア1")
        self.assertIn(f"担当: {linked('エンジニア1', 't-2')}", self.line_of(self.front_text(), "一覧ができた"))

    def test_orchestrator_report_links_the_named_workers(self):
        self.open_desk()
        self.spawn("エンジニア2", "帳票を作る")
        self.run_cli("t-1", "report", "delivered", "両方できた", "--worker", "エンジニア1", "--worker", "エンジニア2",
                     "--worker", "エンジニア1")
        self.run_cli("t-1", "report", "delivered", "名前を書かない報告")
        text = self.front_text()
        self.assertTrue(self.line_of(text, "両方できた").endswith(
            f"担当: {linked('エンジニア1', 't-2')}、{linked('エンジニア2', 't-3')}"))
        self.assertNotIn("担当", self.line_of(text, "名前を書かない報告"))

    def test_project_names_its_child_and_orchestrator_is_told_the_name(self):
        app_a = self.git_repo("app-a")
        self.open_desk()
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(app_a))
        self.run_cli("proj", "spawn", "修正1", "一覧を直す")
        self.run_cli("t-1", "tell", "app-a", "一覧を直す")
        self.run_cli("proj", "report", "done", "一覧を直した", "--for", "2", "--worker", "修正1")
        self.assertTrue(any("一覧を直した（担当 修正1） (event 3)" in s for s in self.sends_to("t-1")))
        self.assertIn(linked("修正1", "t-3"), self.run_cli("t-1", "show", "3").stdout)
        self.assertNotIn("proj)", self.run_cli("t-1", "show", "3").stdout)

    def test_link_stays_on_the_thread_that_did_the_work(self):
        app_a = self.git_repo("app-a")
        self.open_desk()
        self.run_cli("t-1", "project", "add", "app-a", "old", "--path", str(app_a))
        self.run_cli("old", "report", "done", "点検した")
        self.run_cli("t-1", "project", "add", "app-a", "new", "--path", str(app_a), "--force")
        self.assertIn(linked("app-a", "old"), self.run_cli("t-1", "show", "2").stdout)

    def test_worker_name_must_be_one_the_reporter_manages(self):
        self.open_desk()
        refused = self.run_cli("t-1", "report", "delivered", "x", "--worker", "いない人", check=False)
        self.assertIn("いない人 はこの desk にいない", refused.stderr)
        refused = self.run_cli("t-2", "report", "done", "x", "--worker", "エンジニア1", check=False)
        self.assertNotEqual(refused.returncode, 0)


if __name__ == "__main__":
    unittest.main()
