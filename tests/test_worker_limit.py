import fcntl
import json
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from desk_case import DeskCase


class WorkerLimitTest(DeskCase):
    def setUp(self):
        super().setUp()
        self.env["AGENT_DESK_WORKER_LIMIT"] = "2"
        self.open_desk()
        self.running("t-2")

    def running(self, *threads):
        self.threads_file("running", threads)

    def threads_file(self, kind, threads):
        (self.tmp / f"t3.log.{kind}").write_text("".join(f"{t}\n" for t in threads))

    def fill(self):
        self.spawn("調査1", "調べる")
        self.running("t-2", "t-3")

    def tick(self, **kw):
        return self.run_cli("x", "tick", **kw)

    def started(self):
        return [a.split("--title ")[1].split(" --json")[0] for a in self.start_args()[1:]]

    def queue_status(self, thread="t-1"):
        out = self.run_cli(thread, "status").stdout
        return out.split("待ち行列")[1].split("未解決:")[0] if "待ち行列" in out else ""

    def db(self, sql, *args):
        conn = sqlite3.connect(self.env["AGENT_DESK_DB"])
        with conn:
            rows = conn.execute(sql, args).fetchall()
        conn.close()
        return rows

    def test_spawn_over_the_limit_waits_and_starts_when_a_slot_opens(self):
        self.fill()
        self.assertIn("調査2 は待ち行列の1番目", self.spawn("調査2", "続けて調べる").stdout)
        self.tick()
        self.assertEqual(self.started(), ["エンジニア1", "調査1"])
        self.running("t-2")
        self.tick()
        self.assertEqual(self.started(), ["エンジニア1", "調査1", "調査2"])
        self.assertIn("続けて調べる", self.log.read_text())
        self.run_cli("t-4", "report", "progress", "始めた")
        self.assertNotIn("調査2", self.queue_status())

    def test_one_tick_fills_only_the_open_slots_in_the_order_asked(self):
        self.fill()
        for n in (2, 3, 4):
            self.spawn(f"調査{n}", "調べる")
        self.running()
        self.tick()
        self.assertEqual(self.started()[2:], ["調査2", "調査3"])
        self.assertIn("1. 調査4", self.queue_status())

    def test_urgent_goes_to_the_front_even_after_it_was_queued(self):
        self.fill()
        for n in (2, 3):
            self.spawn(f"調査{n}", "調べる")
        self.assertIn("調査4 は待ち行列の1番目", self.spawn("調査4", "急ぎ", "--urgent").stdout)
        self.assertIn("調査3 は待ち行列の1番目", self.run_cli("t-1", "tell", "調査3", "先に頼む", "--urgent").stdout)
        self.running()
        self.tick()
        self.assertEqual(self.started()[2:], ["調査3", "調査4"])
        self.assertIn("先に頼む", self.log.read_text())

    def test_later_spawn_does_not_overtake_the_waiting_ones(self):
        self.fill()
        self.spawn("調査2", "調べる")
        self.running("t-2")
        self.assertIn("待ち行列の1番目", self.spawn("調査3", "調べる").stdout)
        self.assertEqual(self.started()[2:], ["調査2"])

    def test_only_running_workers_take_a_slot(self):
        self.fill()
        self.threads_file("waiting", ["t-2"])
        self.threads_file("background", ["t-3"])
        self.running("t-1", "front")
        self.assertIn("調査2 を起こした", self.spawn("調査2", "調べる").stdout)
        self.assertIn("調査3 を起こした", self.spawn("調査3", "調べる").stdout)

    def test_project_orchestrators_take_no_slot_and_never_wait(self):
        repo = self.git_repo("app-a")
        self.run_cli("t-1", "project", "add", "app-a", "t-p", "--path", str(repo))
        self.running("t-2", "t-p")
        self.assertIn("調査1 を起こした", self.spawn("調査1", "調べる").stdout)
        self.running("t-2", "t-3")
        self.run_cli("t-1", "tell", "app-a", "画面を直す")
        self.assertEqual(len(self.sends_to("t-p")), 1)
        self.assertIn("待ち行列の1番目", self.run_cli("t-p", "spawn", "実装1", "直す").stdout)
        self.assertIn("app-a の配下", self.queue_status())
        self.running()
        self.tick()
        self.assertIn("実装1", self.started())
        self.run_cli("t-p", "tell", "実装1", "続き")

    def test_tell_waits_for_a_stopped_worker_but_reaches_a_running_one(self):
        self.fill()
        self.spawn("調査2", "調べる")
        self.run_cli("t-1", "tell", "調査1", "動いている担当への続き")
        self.assertEqual(len(self.sends_to("t-3")), 1)
        self.running("t-1", "t-2")
        self.tick()
        self.running("t-2", "t-4")
        self.assertIn("待ち行列の1番目", self.run_cli("t-1", "tell", "調査1", "止まった担当への続き").stdout)
        self.assertIn("待ち行列の1番目", self.run_cli("t-1", "tell", "調査1", "もう1つ").stdout)
        self.assertEqual(len(self.sends_to("t-3")), 1)
        self.running("t-2")
        self.tick()
        self.assertRegex(self.sends_to("t-3")[1], "止まった担当への続き.*もう1つ")

    def stop_worker_and_queue_a_tell(self):
        self.fill()
        self.running("t-2", "t-9")
        self.spawn("調査2", "調べる")
        self.running("t-2", "t-4")
        self.assertIn("待ち行列の1番目", self.run_cli("t-1", "tell", "調査1", "先に頼んだ件").stdout)

    def test_failed_tell_returns_the_requests_that_were_waiting(self):
        self.stop_worker_and_queue_a_tell()
        self.running("t-2")
        (self.tmp / "t3.log.nosend").touch()
        p = self.run_cli("t-1", "tell", "調査1", "後の件", check=False)
        self.assertEqual(p.returncode, 1)
        self.assertRegex(p.stderr.replace("\n", " "), "送れない.*先に頼んだ件.*後の件")
        self.assertEqual(self.db("SELECT COUNT(*) FROM queue"), [(0,)])

    def test_simultaneous_tells_to_one_worker_are_all_sent(self):
        (self.tmp / "t3.log.slowsend").touch()
        for limit in ("0", "2"):
            self.env["AGENT_DESK_WORKER_LIMIT"] = limit
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda n: self.run_cli("t-1", "tell", "エンジニア1", f"件{n}"), (1, 2)))
        self.assertEqual(len(self.sends_to("t-2")), 4)

    def test_worker_waiting_for_an_answer_is_told_at_once(self):
        self.fill()
        self.spawn("調査2", "調べる", check=False)
        self.threads_file("waiting", ["t-2"])
        self.run_cli("t-1", "tell", "エンジニア1", "答え")
        self.assertEqual(len(self.sends_to("t-2")), 1)

    def test_unreadable_worker_counts_as_running(self):
        self.fill()
        self.running("t-2")
        self.threads_file("unreadable", ["t-3"])
        self.assertIn("待ち行列の1番目", self.spawn("調査2", "調べる").stdout)

    def listed(self, **statuses):
        rows = [{"threadId": t.replace("_", "-"), "status": s, "waitingForInput": False} for t, s in statuses.items()]
        (self.tmp / "t3.log.list").write_text(json.dumps(rows))

    def test_stopped_workers_in_the_thread_list_do_not_hold_slots(self):
        self.fill()
        self.listed(t_2="running", t_3="failed")
        self.threads_file("unreadable", ["t-2", "t-3"])
        self.assertNotIn("待ち行列", self.spawn("調査2", "調べる").stdout)
        self.assertEqual(self.started(), ["エンジニア1", "調査1", "調査2"])

    def test_listed_running_and_unknown_states_hold_slots(self):
        self.fill()
        self.running()
        self.listed(t_2="running", t_3="starting")
        self.assertIn("待ち行列の1番目", self.spawn("調査2", "調べる").stdout)
        self.listed(t_2="running", t_3="waiting")
        self.tick()
        self.assertEqual(self.started(), ["エンジニア1", "調査1", "調査2"])

    def test_queued_and_waiting_for_input_do_not_hold_slots(self):
        self.fill()
        self.running()
        rows = [{"threadId": "t-2", "status": "queued", "waitingForInput": False},
                {"threadId": "t-3", "status": "running", "waitingForInput": True}]
        (self.tmp / "t3.log.list").write_text(json.dumps(rows))
        self.assertNotIn("待ち行列", self.spawn("調査2", "調べる").stdout)

    def test_the_folder_a_worker_was_spawned_in_is_listed(self):
        repo = str(self.git_repo("app-b"))
        self.spawn("調査1", "調べる", "--project", repo)
        self.spawn("調査2", "調べる")
        self.assertIn(repo, (self.tmp / "t3.log.listed").read_text().split())

    def test_only_plain_spawns_open_the_edit_tools_when_t3_cannot_be_read(self):
        (self.tmp / "t3.log.down").touch()
        self.spawn("調査1", "調べる", "--model", "opus")
        self.assertEqual(self.db("SELECT spawn_failed_at FROM desks"), [(None,)])
        self.spawn("調査2", "調べる")
        self.assertNotEqual(self.db("SELECT spawn_failed_at FROM desks"), [(None,)])

    def test_waiting_name_and_owner_follow_project_registration(self):
        self.stop_worker_and_queue_a_tell()
        self.spawn("app-b", "調べる")
        repo = str(self.git_repo("app-a"))
        p = self.run_cli("t-1", "project", "add", "app-b", "t-p", "--path", repo, check=False)
        self.assertIn("使用済み", p.stderr)
        self.run_cli("t-1", "project", "add", "app-a", "t-p", "--path", repo, "--adopt", "調査1")
        self.assertIn("待ち行列から外した", self.run_cli("t-p", "close", "調査1").stdout)

    def test_project_removed_while_its_worker_is_starting(self):
        repo = self.git_repo("app-a")
        self.run_cli("t-1", "project", "add", "app-a", "t-p", "--path", str(repo))
        (self.tmp / "t3.log.slowstart").touch()
        with ThreadPoolExecutor(1) as pool:
            spawning = pool.submit(self.run_cli, "t-p", "spawn", "実装1", "直す")
            time.sleep(1.5)
            self.run_cli("t-1", "project", "remove", "app-a")
            spawning.result()
        self.assertEqual(self.db("SELECT project FROM sessions WHERE name='実装1'"), [(None,)])

    def test_waiting_worker_is_not_offered_for_cleanup(self):
        self.fill()
        self.run_cli("t-3", "report", "done", "調べた")
        self.running("t-2", "t-9")
        self.spawn("調査2", "調べる")
        self.running("t-2", "t-4")
        self.run_cli("t-1", "tell", "調査1", "続き")
        self.tick()
        self.assertFalse([s for s in self.cleanup_sends() if "調査1" in s])

    def test_close_takes_a_waiting_worker_out_of_the_queue(self):
        self.fill()
        self.spawn("調査2", "調べる")
        self.assertIn("待ち行列から外した", self.run_cli("t-1", "close", "調査2").stdout)
        self.running()
        self.tick()
        self.assertNotIn("調査2", self.started())
        self.spawn("調査2", "同じ名前で頼み直す")

    def test_cycle_waits_once_and_is_not_repeated(self):
        self.fill()
        self.running("t-3", "t-9")
        self.spawn("調査2", "調べる")
        self.running("t-3", "t-4")
        for _ in range(2):
            self.run_cli("x", "cycle", "エンジニア1", "1巡する")
        self.assertEqual(self.sends_to("t-2"), [])
        self.running("t-3")
        self.tick()
        self.assertEqual(self.sends_to("t-2"), ["1巡する"])

    def test_simultaneous_spawns_do_not_exceed_the_limit(self):
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda n: self.spawn(f"調査{n}", "調べる"), range(1, 5)))
        self.assertEqual(len(self.started()), 2)
        self.assertEqual(self.db("SELECT COUNT(*) FROM queue"), [(3,)])

    def test_zero_and_no_setting_mean_no_limit(self):
        self.fill()
        self.spawn("調査2", "調べる")
        self.env["AGENT_DESK_WORKER_LIMIT"] = "0"
        self.assertIn("調査3 を起こした", self.spawn("調査3", "調べる").stdout)
        self.tick()
        self.assertIn("調査2", self.started())
        self.assertEqual(self.queue_status(), "")

    def test_limit_comes_from_the_settings_file(self):
        del self.env["AGENT_DESK_WORKER_LIMIT"]
        self.env["HOME"] = str(self.tmp)
        self.assertIn("調査1 を起こした", self.spawn("調査1", "調べる").stdout)
        self.running("t-2", "t-3")
        path = self.tmp / ".config/agent-desk/worker-limit"
        path.parent.mkdir(parents=True)
        path.write_text("2\n")
        self.assertIn("待ち行列の1番目", self.spawn("調査2", "調べる").stdout)
        path.write_text("八\n")
        self.assertIn("0以上の整数ではない", self.spawn("調査3", "調べる", check=False).stderr)
        self.assertIn("0以上の整数ではない", self.run_cli("t-1", "status").stdout)
        path.write_text("0")
        self.assertIn("調査3 を起こした", self.spawn("調査3", "調べる").stdout)

    def test_front_sees_the_queue(self):
        self.fill()
        self.spawn("調査2", "調べる")
        self.assertIn("1. 調査2: 新しく起こす", self.queue_status("front"))

    def test_nothing_starts_while_t3_cannot_be_read(self):
        self.fill()
        (self.tmp / "t3.log.down").touch()
        self.assertIn("待ち行列の1番目（T3 で", self.spawn("調査2", "調べる").stdout)
        self.assertEqual(self.tick(check=False).returncode, 1)
        self.assertNotIn("調査2", self.started())
        (self.tmp / "t3.log.down").unlink()
        self.running()
        self.tick()
        self.assertIn("調査2", self.started())

    def test_failed_start_is_told_to_the_one_who_asked_and_leaves_the_queue(self):
        self.fill()
        self.spawn("調査2", "調べる")
        self.running()
        (self.tmp / "t3.log.nostart").touch()
        self.tick()
        self.tick()
        self.tick()
        told = [s for s in self.sends_to("t-1") if "調査2 を始められなかった" in s]
        self.assertEqual(len(told), 1)
        self.assertIn("調べる", told[0])
        self.assertIn("起こせない", self.spawn("調査3", "調べる", check=False).stderr)
        (self.tmp / "t3.log.nostart").unlink()
        self.assertIn("調査3 を起こした", self.spawn("調査3", "調べる").stdout)

    def test_start_cut_off_halfway_is_told_and_not_repeated(self):
        self.fill()
        self.spawn("調査2", "調べる")
        self.db("UPDATE queue SET started_at=?", time.time() - 3600)
        self.running()
        self.tick()
        self.assertTrue([s for s in self.sends_to("t-1") if "始まったか分からない" in s])
        self.assertNotIn("調査2", self.started())

    def test_tick_leaves_the_queue_to_the_one_already_starting(self):
        self.fill()
        self.spawn("調査2", "調べる")
        self.running()
        with open(self.tmp / "queue.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with ThreadPoolExecutor(1) as pool:
                ticking = pool.submit(self.tick)
                time.sleep(1.5)
                self.assertNotIn("調査2", self.started())
                fcntl.flock(f, fcntl.LOCK_UN)
                ticking.result()
        self.assertIn("調査2", self.started())

    def test_waiting_worker_goes_back_to_orchestrator_when_its_project_is_removed(self):
        repo = self.git_repo("app-a")
        self.run_cli("t-1", "project", "add", "app-a", "t-p", "--path", str(repo))
        self.fill()
        self.run_cli("t-p", "spawn", "実装1", "直す")
        self.run_cli("t-1", "project", "remove", "app-a")
        self.running()
        self.tick()
        self.assertIn("実装1", self.started())
        self.run_cli("t-1", "tell", "実装1", "続き")


if __name__ == "__main__":
    unittest.main()
