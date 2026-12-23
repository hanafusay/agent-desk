import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk_case import DeskCase  # noqa: E402


class OrchestratorEditTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.env["TMPDIR"] = str(self.tmp)
        self.repo = self.git_repo("app-a")
        self.open_desk()

    def denied(self, thread: str, tool: str = "Edit", **tool_input: str) -> bool:
        tool_input = tool_input or {"file_path": str(self.repo / "main.py")}
        out = self.hook(thread, "pre-tool", {"tool_name": tool, "tool_input": tool_input, "cwd": str(self.repo)})
        return bool(out) and out["permissionDecision"] == "deny"

    def break_t3(self) -> None:
        self.t3_source = (self.tmp / "t3").read_text()
        (self.tmp / "t3").write_text("#!/bin/sh\nexit 1\n")

    def test_only_the_orchestrator_is_stopped(self) -> None:
        self.run_cli("t-1", "project", "add", "app-a", "proj", "--path", str(self.repo))
        for tool in ("Edit", "Write", "MultiEdit"):
            self.assertTrue(self.denied("t-1", tool), tool)
        self.assertTrue(self.denied("t-1", "NotebookEdit", notebook_path=str(self.repo / "a.ipynb")))
        for thread in ("t-2", "proj", "other"):
            self.assertFalse(self.denied(thread), thread)
        for tool, tool_input in (("Read", {"file_path": str(self.repo)}), ("Bash", {"command": "git log"}),
                                 ("Bash", {"command": "agent-desk status"})):
            self.assertFalse(self.denied("t-1", tool, **tool_input), tool)

    def test_temporary_files_outside_git_stay_writable(self) -> None:
        self.assertFalse(self.denied("t-1", "Write", file_path=str(self.tmp / "cards" / "card.json")))
        self.assertTrue(self.denied("t-1", "Write", file_path=str(Path.home() / "agent-desk-test-note.md")))
        self.assertTrue(self.denied("t-1", "Write", file_path=str(self.tmp / "cards" / ".." / "app-a" / "main.py")))
        (self.tmp / "link").symlink_to(self.repo)
        self.assertTrue(self.denied("t-1", "Write", file_path=str(self.tmp / "link" / "main.py")))
        self.assertTrue(self.denied("t-1", "Write", file_path="/tmp/a\0b"))
        self.env["TMPDIR"] = "/nonexistent"
        self.assertTrue(self.denied("t-1"))

    def test_patch_is_judged_by_every_file_in_it(self) -> None:
        note, code = f"*** Add File: {self.tmp / 'card.json'}\n+x\n", "*** Update File: main.py\n+x\n"
        self.assertFalse(self.denied("t-1", "apply_patch", command=f"*** Begin Patch\n{note}*** End Patch"))
        self.assertTrue(self.denied("t-1", "apply_patch", command=f"*** Begin Patch\n{note}{code}*** End Patch"))

    def test_edits_are_allowed_while_workers_cannot_be_started(self) -> None:
        self.break_t3()
        self.assertNotEqual(self.spawn("修正2", "直す", "--project", str(self.repo), check=False).returncode, 0)
        self.assertFalse(self.denied("t-1"))
        self.env["AGENT_DESK_SPAWN_FAILURE_EDIT_SECONDS"] = "0"
        self.assertTrue(self.denied("t-1"))
        del self.env["AGENT_DESK_SPAWN_FAILURE_EDIT_SECONDS"]
        self.assertFalse(self.denied("t-1"))
        (self.tmp / "t3").write_text(self.t3_source)
        self.spawn("修正2", "直す", "--project", str(self.repo))
        self.assertTrue(self.denied("t-1"))

    def test_refused_spawn_is_not_a_failure(self) -> None:
        self.assertNotEqual(self.spawn("エンジニア1", "名前が使用済み", check=False).returncode, 0)
        self.break_t3()
        self.assertNotEqual(self.spawn("修正1", "直す", "--model", "no-such-model", check=False).returncode, 0)
        self.assertTrue(self.denied("t-1"))

    def test_configured_directory_is_writable(self) -> None:
        home = self.tmp / "home"
        config = home / ".config" / "agent-desk" / "orchestrator-writable-dirs"
        config.parent.mkdir(parents=True)
        self.env["HOME"] = str(home)
        notes = Path.home() / "agent-desk-test-notes"
        self.assertTrue(self.denied("t-1", "Write", file_path=str(notes / "a.md")))
        config.write_text(f"{notes}\n")
        self.assertFalse(self.denied("t-1", "Write", file_path=str(notes / "a.md")))

    def test_antigravity_orchestrator_is_judged_by_the_same_rule(self) -> None:
        def decision(path: Path) -> str:
            return self.agy_hook("agy-1", "pre-tool", {"toolCall": {"name": "write_to_file", "args": {"TargetFile": str(path)}}},
                                 thread_id="t-1")["decision"]

        self.assertEqual(decision(self.repo / "main.py"), "deny")
        self.assertEqual(decision(self.tmp / "card.json"), "allow")

    def test_edits_are_allowed_when_the_desk_db_is_broken(self) -> None:
        db = Path(self.env["AGENT_DESK_DB"])
        self.hook("front", "pre-tool", {"tool_name": "Read"})
        self.assertTrue(self.denied("t-1"))

        def only_the_orchestrator_works() -> None:
            self.assertFalse(self.denied("t-1"))
            self.assertFalse(self.denied("t-1", "Bash", command="ls"))
            self.assertTrue(self.denied("front"))
            self.assertTrue(self.denied("t-2"))

        db.chmod(0)
        try:
            only_the_orchestrator_works()
        finally:
            db.chmod(0o600)
        db.unlink()
        only_the_orchestrator_works()
