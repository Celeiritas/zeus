"""zeus-root: the reach check (root/zeus_root/reach.py, design §16.4 step 8, private design 5.6, plan Task 8, D3, D6).

After a done run of an entry that can cut the phone off, root waits up to 600 s for the phone to check in; without a
check-in the paired undo runs by itself (at a tick, at the next runner start if a timer was lost, or at boot), and a
running game delays it by at most reach_game_max_s. Linux only (flock, scripts).
"""
import json
import os
import signal
import time
import unittest
from unittest import mock

from tests.root_support import Phone
from tests.test_root_runner import CLOSE, RunnerCase
from zeus_root import canon, logs, reach, runner, state
from zeus_root.ctx import CmdResult, iso

CLOSE_SCRIPT = "#!/bin/sh\necho close $ZEUS_ROOT_RUN\necho ZEUS_STAGE=change\nexit 0\n"
OPEN_SCRIPT = "#!/bin/sh\necho open $ZEUS_ROOT_RUN\necho ZEUS_STAGE=change\nexit 0\n"
SYSTEMCTL = "/usr/bin/systemctl"


class ReachCase(RunnerCase):
    def setUp(self):
        super().setUp()
        self.scripts(close_media_lan=CLOSE_SCRIPT, open_media_lan=OPEN_SCRIPT)
        self.close = Phone(self.ctx, action="close-media-lan")
        self.open = Phone(self.ctx, action="open-media-lan")

    def closed(self):
        """Close the media ports (a done run that can cut the phone off): it now waits for a check-in."""
        rec = self.close.record()
        self.put(rec)
        self.start()
        return rec, self.run_of(rec)

    def reach_file(self, run, done=False):
        return self.ctx.lib / "reach" / ("done" if done else "") / (run + ".json")

    def timer(self, verb, run):
        return self.ctx.cmd.calls.count([SYSTEMCTL, verb, "zeus-root-reach@%s.timer" % run])

    def tick(self, run, code=0):
        self.assertEqual(reach.tick(self.ctx, run), code)

    def waits(self, run):
        self.assertTrue(self.reach_file(run).exists())
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "waiting")

    def put_back_lines(self, run, reason, reach_word="undone", outcome="undone"):
        urun = "u" + run[1:]
        lines = self.lines(run) + self.lines(urun)
        self.assertEqual([(x["run"], x["outcome"], x.get("reach")) for x in lines],
                         [(run, "done", reach_word), (urun, outcome, None)])
        self.assertEqual((lines[1]["of"], lines[1]["action"], lines[1]["reason"]), (run, "open-media-lan", reason))
        return lines


class WaitTest(ReachCase):
    def test_waiting_after_a_run_that_can_cut_you_off(self):
        """D6: one line per try, written when it is final: the run's line waits in its reach file (root 600)."""
        rec, run = self.closed()
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["deadline"], res["remind_at"]),
                         ("waiting", iso(self.ctx, self.t0 + 600), iso(self.ctx, self.t0 + 300)))
        self.assertEqual(self.lines(run), [])
        self.assertEqual(self.timer("start", run), 2)        # before the script (armed), and when the wait begins
        path = self.reach_file(run)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        doc = json.loads(path.read_bytes())
        self.assertEqual((doc["action"], doc["undo"], doc["node_id"], doc["login"], doc["deadline"],
                          doc["game_wait_start"]),
                         ("close-media-lan", "open-media-lan", "nTEST1CNTRL", "owner@example.com", self.t0 + 600, None))
        self.assertEqual(doc["pending"]["outcome"], "done")
        logs.assert_no_ids(doc)
        self.assertEqual(self.attention(), [])

    def test_reminder_fields(self):
        _, run = self.closed()
        doc = json.loads(self.reach_file(run).read_bytes())
        self.assertEqual(doc["remind_at"], doc["deadline"] - 300)

    def test_kept(self):
        rec, run = self.closed()
        self.at(120)
        self.put(self.close.check_in(run))
        self.start()
        line = self.line(rec)
        self.assertEqual((line["outcome"], line["reach"], line["exit"]), ("done", "kept", 0))
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["deadline"], res["remind_at"]), ("done", None, None))
        self.assertEqual(self.timer("stop", run), 1)
        self.assertFalse(self.reach_file(run).exists())
        self.assertTrue(self.reach_file(run, done=True).exists())
        self.at(700)
        self.tick(run)
        self.assertEqual(self.ran(), [run])
        self.assertEqual(self.attention(), [])
        self.chain_ok()

    def test_check_in_from_other_device_or_login_ignored(self):
        _, run = self.closed()
        for i, seen in enumerate(({"node_id": "nOTHERDEVICE"}, {"login": "other@example.com"})):
            with self.subTest(seen=seen):
                self.at(10 + i)
                self.put(self.close.check_in(run, **seen))
                self.start()
                line = self.lines(run)[-1]
                self.assertEqual((line["outcome"], line["reason"], line["class"]),
                                 ("refused", "check-in-refused", "garbage"))
                self.waits(run)
        self.put(self.close.check_in("r" + "9" * 20))
        self.start()
        self.assertEqual(self.lines("r" + "9" * 20)[0]["reason"], "check-in-refused")
        self.assertEqual(len([x for x in self.lines() if x.get("reason") == "check-in-refused"]), 3)
        self.assertEqual(state.refusals_in_hour(self.ctx, "counted"), 0)
        self.assertEqual(self.attention(), [])

    def test_a_check_in_after_the_deadline_comes_too_late(self):
        """The runner puts back every passed deadline before it reads the inbox, so a late check-in finds no wait."""
        _, run = self.closed()
        self.at(601)
        self.put(self.close.check_in(run))
        self.start()
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")
        self.assertEqual(self.lines(run)[-1]["reason"], "check-in-refused")

    def test_a_late_check_in_keeps_nothing_while_root_files_are_broken(self):
        """Review N1: with root's files broken no put-back runs, so the wait is still there after its deadline; a
        check-in then keeps nothing, and the put-back follows once the files are fixed."""
        _, run = self.closed()
        self.at(700)
        os.chmod(self.ctx.etc / "config.json", 0o666)
        self.put(self.close.check_in(run))
        self.start()
        self.assertEqual(self.lines(run)[-1]["reason"], "check-in-refused")
        self.waits(run)
        os.chmod(self.ctx.etc / "config.json", 0o644)
        self.at(760)
        self.start()
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_late_check_in_keeps_nothing_during_the_game_wait(self):
        _, run = self.closed()
        self.game()
        self.at(700)
        self.tick(run)
        self.put(self.close.check_in(run))
        self.start()
        self.assertEqual(self.lines(run)[-1]["reason"], "check-in-refused")
        self.waits(run)
        self.at(700 + 900)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")


class Killed(BaseException):
    """A kill (SIGTERM, a power cut) in the middle of a finish: nothing catches it."""


class FinishTest(ReachCase):
    """Review S4: a kept or superseded wait says `final` in its reach file before its one line is written, so a kill
    at any point of the finish neither loses that line, nor writes it twice, nor lets a put-back follow."""

    def kill_once(self, target, name, when=lambda *a, **k: True):
        real, done = getattr(target, name), []

        def wrapper(*args, **kwargs):
            if not done and when(*args, **kwargs):
                done.append(1)
                raise Killed(name)
            return real(*args, **kwargs)
        return mock.patch.object(target, name, wrapper)

    def recover(self, how, run):
        if how == "start":
            self.start()
        elif how == "tick":
            self.tick(run)
        else:
            self.assertEqual(reach.boot(self.ctx), 0)

    def check_kept(self, rec, run):
        self.assertEqual([(x["outcome"], x.get("reach")) for x in self.lines(run)], [("done", "kept")])
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "done")
        self.assertFalse(self.reach_file(run).exists())
        self.assertTrue(self.reach_file(run, done=True).exists())
        self.assertEqual(self.ran(), [run])                  # never put back

    def test_killed_at_each_step_of_a_check_in(self):
        steps = {
            "before the line": (logs, "append_run", lambda ctx, line: "reach" in line),
            "before the result": (logs, "write_result", lambda ctx, run, **f: f.get("state") == "done"),
            "before the move": (reach, "_close", lambda *a: True),
            "while the timer stops": ("ctx", "cmd", lambda argv, timeout: argv[1:2] == ["stop"]),
        }
        for i, (what, (target, name, when)) in enumerate(steps.items()):
            for how in ("start", "tick", "boot"):
                with self.subTest(what=what, how=how):
                    self.setUp()
                    rec, run = self.closed()
                    self.at(120)
                    self.put(self.close.check_in(run))
                    with self.kill_once(self.ctx if target == "ctx" else target, name, when):   # the new setUp's ctx
                        with self.assertRaises(Killed):
                            runner.start(self.ctx)
                    self.at(700)                          # past the deadline: a put-back would follow if it could
                    self.recover(how, run)
                    if how == "boot":
                        self.check_kept(rec, run)         # boot itself finished it, not the start below (re-check)
                    if how != "start":
                        self.start()                      # the check-in left in work/ is a leftover now
                    self.check_kept(rec, run)
                    self.chain_ok()

    def test_killed_while_superseding(self):
        _, run = self.closed()
        self.at(10)
        opened = self.open.record()
        self.put(opened)
        with self.kill_once(reach, "_close"):
            with self.assertRaises(Killed):
                runner.start(self.ctx)
        self.assertEqual(json.loads(self.reach_file(run).read_bytes())["final"], "superseded")
        self.at(700)
        self.tick(run)
        self.assertEqual([(x["outcome"], x.get("reach")) for x in self.lines(run)], [("done", "superseded")])
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["sentence"]),
                         ("superseded", CLOSE + " was followed by a newer run, so it is not put back."))
        self.assertNotIn("u" + run[1:], self.ran())

    def test_a_tick_finishes_a_final_file_while_root_files_are_broken(self):
        """A file that says final needs none of root's files: the tick finishes it, with no file-rules line."""
        rec, run = self.closed()
        self.at(120)
        self.put(self.close.check_in(run))
        with self.kill_once(logs, "append_run", lambda ctx, line: "reach" in line):
            with self.assertRaises(Killed):
                runner.start(self.ctx)
        os.chmod(self.ctx.etc / "config.json", 0o666)
        self.at(700)
        self.tick(run)
        self.check_kept(rec, run)
        self.assertEqual(self.kinds(), [])

    def test_a_check_in_meets_a_final_file_while_root_files_are_broken(self):
        """With root's files broken a start skips due(), so check_in itself meets the final file and finishes it as
        it says: superseded refuses the check-in (one garbage line), kept accepts it."""
        for final, state_word, extra in (("superseded", "superseded", ["check-in-refused"]), ("kept", "done", [])):
            with self.subTest(final=final):
                self.setUp()
                _, run = self.closed()
                doc = json.loads(self.reach_file(run).read_bytes())
                doc["final"] = final
                state.write_file(self.reach_file(run), json.dumps(doc).encode(), 0o600)
                os.chmod(self.ctx.etc / "config.json", 0o666)
                self.at(30)
                self.put(self.close.check_in(run))
                self.start()
                self.assertEqual(logs.read_result(self.ctx, run)["state"], state_word)
                self.assertEqual([x.get("reach") or x.get("reason") for x in self.lines(run)], [final] + extra)
                self.assertFalse(self.reach_file(run).exists())

    def test_a_tick_finishes_a_final_file_before_its_deadline(self):
        """Re-check 2 note 1: a file that says final is finished at the next tick, its deadline not yet passed, so the
        line a kill left unwritten comes within the minute."""
        rec, run = self.closed()
        self.at(120)
        self.put(self.close.check_in(run))
        with self.kill_once(logs, "append_run", lambda ctx, line: "reach" in line):
            with self.assertRaises(Killed):
                runner.start(self.ctx)
        self.at(130)
        self.tick(run)
        self.check_kept(rec, run)

    def test_a_check_in_after_the_deadline_meets_a_final_file(self):
        """Re-check 2 note 2: a check-in that comes after the deadline still finishes a file that says final, as it
        says (root's files broken, so due() leaves it to check_in)."""
        for final, state_word, extra in (("superseded", "superseded", ["check-in-refused"]), ("kept", "done", [])):
            with self.subTest(final=final):
                self.setUp()
                _, run = self.closed()
                doc = json.loads(self.reach_file(run).read_bytes())
                doc["final"] = final
                state.write_file(self.reach_file(run), json.dumps(doc).encode(), 0o600)
                os.chmod(self.ctx.etc / "config.json", 0o666)
                self.at(700)
                self.put(self.close.check_in(run))
                self.start()
                self.assertEqual(logs.read_result(self.ctx, run)["state"], state_word)
                self.assertEqual([x.get("reach") or x.get("reason") for x in self.lines(run)], [final] + extra)
                self.assertFalse(self.reach_file(run).exists())

    def test_a_check_in_for_a_superseded_finish_is_refused(self):
        """With root's files in order the start's due() finishes the file before the inbox is read, so the check-in
        finds no wait."""
        _, run = self.closed()
        doc = json.loads(self.reach_file(run).read_bytes())
        doc["final"] = "superseded"
        state.write_file(self.reach_file(run), json.dumps(doc).encode(), 0o600)
        self.at(30)
        self.put(self.close.check_in(run))
        self.start()
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "superseded")
        self.assertEqual([x.get("reach") or x.get("reason") for x in self.lines(run)],
                         ["superseded", "check-in-refused"])

    def test_an_unknown_final_is_broken(self):
        _, run = self.closed()
        doc = json.loads(self.reach_file(run).read_bytes())
        doc["final"] = "undone"
        state.write_file(self.reach_file(run), json.dumps(doc).encode(), 0o600)
        with self.assertRaises(state.Broken):
            reach.waiting(self.ctx)


class PutBackTest(ReachCase):
    def test_fired(self):
        _, run = self.closed()
        self.at(599)
        self.tick(run)
        self.waits(run)
        self.at(600)
        self.tick(run)
        urun = "u" + run[1:]
        self.put_back_lines(run, "no check-in")
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["undo_ran"], res["undo_ok"], res["deadline"]), ("undone", True, True, None))
        self.assertEqual(res["sentence"], CLOSE + " was put back: your phone did not check in.")
        self.assertEqual([(a["kind"], a["run"], a["sentence"]) for a in self.attention()],
                         [("put-back", run, CLOSE + " was put back: your phone did not check in")])
        self.assertIn("open " + urun, self.script_log(urun))
        self.assertTrue(self.reach_file(run, done=True).exists())
        self.assertEqual(self.timer("stop", run), 1)
        self.at(660)
        self.tick(run)                       # a later tick finds no wait: stops its timer, runs nothing
        self.assertEqual(self.timer("stop", run), 2)
        self.assertEqual(self.ran(), [run, urun])
        self.chain_ok()

    def test_put_back_whose_undo_fails(self):
        _, run = self.closed()
        with open(self.script_file("open-media-lan"), "a") as f:
            f.write("# changed after the list was made\n")
        self.at(600)
        self.tick(run)
        self.put_back_lines(run, "no check-in", reach_word="undo-failed", outcome="failed")
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["undo_ran"], res["undo_ok"]), ("failed", False, False))
        self.assertEqual(self.kinds(), ["undo-failed"])
        self.assertEqual(self.ran(), [run])

    def test_put_back_whose_undo_cannot_start(self):
        """Review N7: an undo that could not start did not run."""
        _, run = self.closed()
        os.chmod(self.script_file("open-media-lan"), 0o644)
        self.at(600)
        self.tick(run)
        self.put_back_lines(run, "no check-in", reach_word="undo-failed", outcome="failed")
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["undo_ran"], res["undo_ok"]), ("failed", False, False))
        self.assertFalse(self.lines("u" + run[1:])[0]["undo_ran"])
        self.assertEqual(self.lines("u" + run[1:])[0]["exit"], 127)

    def test_game_ceiling(self):
        """A game running at the tick delays the put-back by at most reach_game_max_s (900 s), counted from the first
        tick that saw it."""
        _, run = self.closed()
        self.game()
        self.at(650)
        self.tick(run)
        self.assertEqual(json.loads(self.reach_file(run).read_bytes())["game_wait_start"], self.t0 + 650)
        self.at(650 + 899)
        self.tick(run)
        self.waits(run)
        self.at(650 + 900)
        self.tick(run)
        self.put_back_lines(run, "no check-in, after 15 minutes of game")
        self.assertEqual(logs.read_result(self.ctx, run)["sentence"],
                         CLOSE + " was put back: your phone did not check in (after 15 minutes of game).")

    def test_put_back_busy_waits_for_next_tick(self):
        _, run = self.closed()
        self.at(600)
        with self.lock_held():
            self.tick(run)
        self.waits(run)
        self.assertEqual(self.ran(), [run])
        self.at(660)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_broken_root_files_hold_the_put_back(self):
        """Design §16.3: root's own files broken means nothing runs, a put-back included; the next tick tries again."""
        _, run = self.closed()
        os.chmod(self.ctx.etc / "config.json", 0o666)
        self.at(600)
        self.tick(run, code=1)
        self.waits(run)
        self.assertEqual(self.kinds(), ["file-rules"])
        os.chmod(self.ctx.etc / "config.json", 0o644)
        self.at(660)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_lost_timer_handled_at_runner_start(self):
        """No tick came (the timer was lost): the next runner start puts back first, and that put-back is its one
        script, so a record in the same start is refused busy."""
        _, run = self.closed()
        self.at(601)
        other = Phone(self.ctx).record()
        self.put(other)
        self.start()
        self.put_back_lines(run, "no check-in")
        self.assertEqual(self.line(other)["reason"], "busy")


class SupersedeTest(ReachCase):
    def test_pair_superseded(self):
        """S10: a done run of the pair's other side ends the waiting check as superseded; it is never put back."""
        _, run = self.closed()
        self.at(10)
        opened = self.open.record()
        self.put(opened)
        self.start()
        lines = self.lines(run)
        self.assertEqual([(x["outcome"], x["reach"]) for x in lines], [("done", "superseded")])
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["sentence"]),
                         ("superseded", CLOSE + " was followed by a newer run, so it is not put back."))
        self.assertEqual(self.timer("stop", run), 1)
        self.waits(self.run_of(opened))
        self.at(700)
        self.tick(run)
        self.assertEqual(sorted(self.ran()), sorted([run, self.run_of(opened)]))
        self.assertEqual(self.attention(), [])

    def test_same_action_again_supersedes_the_older_wait(self):
        _, first = self.closed()
        self.at(200)
        _, second = self.closed()
        self.assertEqual(logs.read_result(self.ctx, first)["state"], "superseded")
        self.waits(second)
        self.assertEqual(len(reach.waiting(self.ctx)), 1)

    def test_superseded_only_on_done(self):
        _, run = self.closed()
        self.scripts(open_media_lan="#!/bin/sh\necho checking\nexit 1\n")
        self.at(10)
        opened = self.open.record()
        self.put(opened)
        self.start()
        self.assertEqual(logs.read_result(self.ctx, self.run_of(opened))["state"], "stopped")
        self.waits(run)


class BootTest(ReachCase):
    def test_restart_in_the_middle_deadline_passed(self):
        """At boot a passed deadline is put back at once, with no game wait: no check-in is trusted across a restart."""
        _, run = self.closed()
        self.game()
        self.at(700)
        self.assertEqual(reach.boot(self.ctx), 0)
        self.put_back_lines(run, "no check-in, after a restart")
        self.assertEqual(logs.read_result(self.ctx, run)["sentence"],
                         CLOSE + " was put back: your phone did not check in (after a restart).")

    def test_restart_in_the_middle_deadline_not_passed(self):
        _, run = self.closed()
        self.at(100)
        self.assertEqual(reach.boot(self.ctx), 0)
        self.assertEqual(self.timer("start", run), 3)
        self.waits(run)
        self.assertEqual(self.ran(), [run])

    def test_boot_timer_that_will_not_start_buzzes(self):
        _, run = self.closed()
        self.ctx.cmd.answers[(SYSTEMCTL, "start", "zeus-root-reach@%s.timer" % run)] = CmdResult(1, "", "failed")
        self.at(100)
        self.assertEqual(reach.boot(self.ctx), 0)
        self.assertEqual(self.kinds(), ["watcher-failed"])
        self.waits(run)

    def test_a_title_that_does_not_open_names_the_run(self):
        """Re-check 2 note 3: a reach file that fails to open for a watcher-failed title (an OSError, not a file that
        reads wrong) gives the run id as the title, and boot goes on."""
        _, run = self.closed()
        self.ctx.cmd.answers[(SYSTEMCTL, "start", "zeus-root-reach@%s.timer" % run)] = CmdResult(1, "", "failed")
        real, done = reach._load, []

        def load(path):
            if not done:
                done.append(1)
                raise PermissionError(13, "Permission denied")
            return real(path)
        self.at(100)
        with mock.patch.object(reach, "_load", load):
            self.assertEqual(reach.boot(self.ctx), 0)
        self.assertEqual(self.kinds(), ["watcher-failed"])
        self.assertIn(run, self.attention()[0]["sentence"])
        self.waits(run)

    def test_boot_quarantines_leftovers(self):
        rec = Phone(self.ctx).record()
        self.put(rec, folder="work")
        self.assertEqual(reach.boot(self.ctx), 0)
        self.assertEqual(self.folder("work"), [])
        self.assertIsNotNone(self.kept_until(rec["nonce"]))

    def test_boot_with_broken_files_runs_nothing(self):
        _, run = self.closed()
        os.chmod(self.ctx.etc / "config.json", 0o666)
        self.at(700)
        self.assertEqual(reach.boot(self.ctx), 1)
        self.waits(run)
        self.assertEqual(self.kinds(), ["file-rules"])

    def test_boot_with_broken_files_restarts_the_timers(self):
        """Review S3: the timers start first, so once the owner fixes the files a tick puts back; nothing needs the
        phone the change may have cut off."""
        _, run = self.closed()
        os.chmod(self.ctx.etc / "config.json", 0o666)
        self.at(100)
        self.assertEqual(reach.boot(self.ctx), 1)
        self.assertEqual(self.timer("start", run), 3)
        os.chmod(self.ctx.etc / "config.json", 0o644)
        self.at(700)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_files_that_break_while_boot_restarts_the_timers_hold_the_put_back(self):
        """Re-check M1: boot loads root's files again once it holds lib/lock; files that broke while it restarted the
        timers (or waited for the lock) run nothing, not even a put-back."""
        _, run = self.closed()
        real, broke = self.ctx.cmd, []

        def cmd(argv, timeout):
            if argv[1:2] == ["start"] and not broke:
                os.chmod(self.ctx.etc / "config.json", 0o666)
                broke.append(1)
            return real(argv, timeout)
        self.ctx.cmd = cmd
        self.at(700)
        self.assertEqual(reach.boot(self.ctx), 1)
        self.ctx.cmd = real
        self.waits(run)
        self.assertEqual(self.ran(), [run])
        self.assertEqual(self.kinds(), ["file-rules"])
        os.chmod(self.ctx.etc / "config.json", 0o644)
        self.at(760)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_one_unreadable_reach_file_still_restarts_the_other_timers(self):
        """Re-check SF1: boot starts a timer for every wait by its file name, before anything is parsed; the
        unreadable file then stops boot (and its own tick fails), while every other wait keeps its heartbeat."""
        _, run = self.closed()
        bad = "r" + "f" * 20
        path = self.ctx.lib / "reach" / (bad + ".json")
        path.write_bytes(b'{"run": "%s"}' % bad.encode())
        os.chmod(path, 0o600)
        self.at(100)
        with self.assertRaises(state.Broken):
            reach.boot(self.ctx)
        self.assertEqual((self.timer("start", run), self.timer("start", bad)), (3, 1))
        self.at(700)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")
        with self.assertRaises(state.Broken):
            reach.tick(self.ctx, bad)

    def test_a_final_file_gets_its_timer_at_boot(self):
        """Re-check note 3: a wait that says final also gets its timer at boot, so with lib/lock held at boot (or
        root's files broken) its tick finishes it within the minute, not at the next runner start."""
        rec, run = self.closed()
        self.at(120)
        self.put(self.close.check_in(run))
        real = logs.append_run

        def append(ctx, line):
            if "reach" in line:
                raise Killed("kill before the line")
            return real(ctx, line)
        with mock.patch.object(logs, "append_run", append):
            with self.assertRaises(Killed):
                runner.start(self.ctx)
        self.at(700)
        with self.lock_held():
            self.assertEqual(reach.boot(self.ctx), 1)
        self.assertEqual(self.timer("start", run), 3)
        self.tick(run)
        self.assertEqual([(x["outcome"], x.get("reach")) for x in self.lines(run)], [("done", "kept")])
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "done")
        self.assertEqual(self.ran(), [run])

    def test_boot_with_the_lock_held_restarts_the_timers(self):
        rec = Phone(self.ctx).record()
        _, run = self.closed()
        self.put(rec, folder="work")
        self.at(100)
        with self.lock_held():
            self.assertEqual(reach.boot(self.ctx), 1)
        self.assertEqual(self.timer("start", run), 3)
        self.waits(run)
        self.assertEqual(len(self.folder("work")), 1)        # leftovers wait for the lock
        self.at(700)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_timer_that_does_not_start_at_begin(self):
        """The wait still ends: at the next runner start or at boot (due), and the owner hears the timer failed."""
        from zeus_root import canon
        nonce = "A" * 42 + "E"
        run = canon.run_id(nonce)
        real, starts = self.ctx.cmd, []

        def cmd(argv, timeout):
            starts.extend([1] if argv[1:2] == ["start"] else [])
            return CmdResult(1, "", "") if len(starts) == 2 and argv[1:2] == ["start"] else real(argv, timeout)
        self.ctx.cmd = cmd
        self.put(self.close.record(nonce=nonce))
        self.start()
        self.waits(run)
        self.assertEqual([(a["kind"], a["run"]) for a in self.attention()], [("watcher-failed", run)])
        self.at(601)
        self.start()
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_wait_that_goes_on_after_a_restart_can_still_be_kept(self):
        """/run is empty after a restart, so boot writes the `waiting` result again: the gate passes a check-in on only
        while root's result says waiting."""
        rec, run = self.closed()
        before = logs.read_result(self.ctx, run)
        os.unlink(self.ctx.run / "results" / (run + ".json"))
        self.at(100)
        self.assertEqual(reach.boot(self.ctx), 0)
        after = logs.read_result(self.ctx, run)
        same = ("run", "action", "state", "started", "deadline", "remind_at")
        self.assertEqual([after[k] for k in same], [before[k] for k in same])
        self.at(120)
        self.put(self.close.check_in(run))
        self.start()
        self.assertEqual(self.line(rec)["reach"], "kept")


class ArmedTest(ReachCase):
    """Z3: the wait is on disk before the script starts, so a start that dies while the script runs is put back."""

    def killed(self, after_the_script=True):
        """A start killed in the middle of the script of `close-media-lan` (or just before it)."""
        real = runner.run_entry

        def run_entry(ctx, *args):
            if after_the_script:
                real(ctx, *args)
            raise Killed("in the script")
        rec = self.close.record()
        self.put(rec)
        with mock.patch.object(runner, "run_entry", run_entry):
            with self.assertRaises(Killed):
                runner.start(self.ctx)
        run = self.run_of(rec)
        self.assertTrue(json.loads(self.reach_file(run).read_bytes())["armed"])
        return rec, run

    def was_put_back(self, run):
        urun = "u" + run[1:]
        lines = self.lines(run) + self.lines(urun)
        self.assertEqual([(x["run"], x["outcome"], x.get("reach"), x.get("crashed"), x.get("reason")) for x in lines],
                         [(run, "failed", "undone", True, None),
                          (urun, "undone", None, None, "root stopped before it was finished")])
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["undo_ran"], res["undo_ok"], res["sentence"]),
                         ("undone", True, True, CLOSE + " was put back: root stopped before it was finished."))
        self.assertEqual([(a["kind"], a["sentence"]) for a in self.attention()],
                         [("put-back", CLOSE + " was put back: root stopped before it was finished")])
        self.assertFalse(self.reach_file(run).exists())
        self.assertEqual(self.ran().count(urun), 1)
        self.chain_ok()

    def test_the_file_and_the_timer_come_before_the_script(self):
        seen, real = [], runner.run_entry

        def run_entry(ctx, entry, run, *args):
            doc = json.loads(self.reach_file(run).read_bytes())
            seen.append((doc["armed"], doc["final"], doc["pending"]["outcome"], self.timer("start", run)))
            return real(ctx, entry, run, *args)
        with mock.patch.object(runner, "run_entry", run_entry):
            _, run = self.closed()
        self.assertEqual(seen, [(True, None, "failed", 1)])
        doc = json.loads(self.reach_file(run).read_bytes())
        self.assertEqual((doc["armed"], doc["pending"]["outcome"]), (False, "done"))
        self.assertNotIn("crashed", doc["pending"])

    def test_killed_in_the_script_is_put_back_by_whoever_comes_next(self):
        """At once: its deadline does not matter, because nobody knows how far the script came."""
        for how in ("start", "tick", "boot"):
            for after in (True, False):
                with self.subTest(how=how, after_the_script=after):
                    self.setUp()
                    _, run = self.killed(after)
                    self.at(1)
                    if how == "start":
                        self.start()
                    elif how == "tick":
                        self.tick(run)
                    else:
                        self.assertEqual(reach.boot(self.ctx), 0)
                    self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")       # it did, not the start below
                    if how != "start":
                        self.start()                     # the record is a leftover now, and it never runs again
                    self.was_put_back(run)
                    self.assertEqual(self.folder("work"), [])

    def test_review_live_undo_excludes_a_second_tick_after_parent_death(self):
        """Test process lifetime only. No systemd here to kill the orphan on behalf of the runner."""
        import sys
        started = self.ctx.lib / "undo-started"
        release = self.ctx.lib / "release"
        finished = self.ctx.lib / "finished"
        overlap = self.ctx.lib / "overlap"
        self.scripts(open_media_lan=f"""#!{sys.executable}
import fcntl
import time
from pathlib import Path
with open({str(started)!r}, 'a') as marker:
    try:
        fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        Path({str(overlap)!r}).touch()
    else:
        marker.write('ready')
        marker.flush()
        end = time.monotonic() + 8
        while not Path({str(release)!r}).exists() and time.monotonic() < end:
            time.sleep(0.01)
        Path({str(finished)!r}).touch()
""")
        _, run = self.closed()
        self.at(601)
        parent = os.fork()
        if parent == 0:
            try:
                reach.tick(self.ctx, run)
            finally:
                os._exit(1)
        try:
            limit = time.monotonic() + 5
            while not (started.exists() and started.stat().st_size) and time.monotonic() < limit:
                time.sleep(0.01)
        finally:
            os.kill(parent, signal.SIGKILL)
            os.waitpid(parent, 0)
        try:
            self.assertTrue(started.exists() and started.stat().st_size, "first undo did not start")
            reach.tick(self.ctx, run)
            self.assertFalse(overlap.exists(), "two undo scripts ran together")
        finally:
            release.touch()
            limit = time.monotonic() + 2
            while not finished.exists() and time.monotonic() < limit:
                time.sleep(0.01)

    def test_a_real_kill_while_the_script_runs(self):
        """SIGKILL to the start and its script, as the end of a unit or a power cut does it."""
        mark = self.ctx.lib / "started"
        self.scripts(close_media_lan="#!/bin/sh\necho $$ > %s.new && mv %s.new %s\necho ZEUS_STAGE=change\nsleep 30\n"
                     % (mark, mark, mark))
        rec = self.close.record()
        self.put(rec)
        pid = os.fork()
        if pid == 0:
            try:
                runner.start(self.ctx)
            finally:
                os._exit(1)
        end = time.monotonic() + 8
        while not mark.exists() and time.monotonic() < end:
            time.sleep(0.02)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        os.killpg(int(mark.read_text()), signal.SIGKILL)
        self.start()
        self.was_put_back(self.run_of(rec))

    def test_a_check_in_does_not_keep_a_change_that_was_cut_off(self):
        """Root's files broken, so the put-back must wait: the check-in still keeps nothing."""
        _, run = self.killed()
        os.chmod(self.ctx.etc / "config.json", 0o666)
        self.put(self.close.check_in(run))
        self.start()
        self.assertEqual(self.lines(run)[-1]["reason"], "check-in-refused")
        self.assertTrue(self.reach_file(run).exists())
        self.assertEqual(logs.read_result(self.ctx, run)["sentence"],
                         "Root stopped while This action ran, so it may be half done; it will be put back.")
        os.chmod(self.ctx.etc / "config.json", 0o644)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_game_does_not_delay_this_put_back(self):
        """Design §16.7: after a crash the change comes off at once; the 15 minutes of a game are for every other one."""
        for how in ("tick", "start", "boot"):
            with self.subTest(how):
                self.setUp()
                self.game()
                with mock.patch.object(runner.games, "running", return_value=None):     # the game began after the check
                    _, run = self.killed()
                if how == "tick":
                    self.tick(run)
                elif how == "start":
                    self.start()
                else:
                    self.assertEqual(reach.boot(self.ctx), 0)
                self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_running_start_is_not_taken_for_a_dead_one(self):
        """A tick that comes while the script still runs finds lib/lock held and does nothing."""
        real = runner.run_entry

        def run_entry(ctx, entry, run, *args):
            self.tick(run)
            return real(ctx, entry, run, *args)
        with mock.patch.object(runner, "run_entry", run_entry):
            _, run = self.closed()
        self.waits(run)
        self.assertEqual(self.ran(), [run])

    def test_a_run_that_ends_otherwise_leaves_no_wait(self):
        cases = {"stopped": "#!/bin/sh\nexit 2\n", "failed": "#!/bin/sh\necho ZEUS_STAGE=change\nexit 3\n"}
        for state_word, script in cases.items():
            with self.subTest(state_word):
                self.setUp()
                self.scripts(close_media_lan=script)
                _, run = self.closed()
                self.assertEqual(logs.read_result(self.ctx, run)["state"], state_word)
                self.assertEqual(reach.waiting(self.ctx), [])
                self.assertEqual((self.timer("start", run), self.timer("stop", run)), (1, 1))
                self.at(700)
                self.tick(run)
                self.start()
                self.assertEqual(self.lines(run)[0]["outcome"], state_word)
                self.assertEqual(len(self.lines(run)), 1)

    def test_a_script_that_changed_at_the_last_moment_leaves_no_wait(self):
        real = runner.script_matches
        answers = [True, False]
        with mock.patch.object(runner, "script_matches", lambda *a: answers.pop(0) if answers else real(*a)):
            _, run = self.closed()
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "stopped")
        self.assertEqual(reach.waiting(self.ctx), [])

    def test_an_entry_that_cannot_cut_off_is_never_armed(self):
        rec = Phone(self.ctx).record()
        self.put(rec)
        with mock.patch.object(reach, "arm", side_effect=AssertionError):
            self.start()
        self.assertEqual(self.result(rec)["state"], "done")


class BootClock:
    """A fake ctx.boot: this boot's id and seconds since it began, moved by the test, never by the wall clock."""

    def __init__(self, t=5000.0):
        self.id, self.t = "boot-one", t

    def __call__(self):
        return (self.id, self.t)


class ClockTest(ReachCase):
    """Z3: a deadline counts on the wall clock and on the seconds since this boot; whichever passes first counts."""

    def setUp(self):
        super().setUp()
        self.boot = self.ctx.boot = BootClock()

    def later(self, seconds, wall=None):
        self.boot.t += seconds
        self.ctx.now.t += seconds if wall is None else wall

    def test_a_wall_clock_set_back_does_not_put_back_late(self):
        _, run = self.closed()
        self.later(599, wall=-3600)
        self.tick(run)
        self.waits(run)
        self.later(1)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_wall_clock_set_back_keeps_no_late_check_in(self):
        _, run = self.closed()
        self.later(700, wall=-3600)
        os.chmod(self.ctx.etc / "config.json", 0o666)          # no put-back runs, so the wait is still there
        self.put(self.close.check_in(run))
        self.start()
        self.assertEqual(self.lines(run)[-1]["reason"], "check-in-refused")

    def test_a_wall_clock_set_ahead_puts_back_early_never_late(self):
        _, run = self.closed()
        self.later(10, wall=3600)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_another_boot_s_seconds_say_nothing(self):
        """After a restart the boot clock starts again, so only the wall clock counts for an older wait."""
        _, run = self.closed()
        self.boot.id, self.boot.t = "boot-two", 99999.0
        self.at(100)
        self.tick(run)
        self.waits(run)
        self.at(600)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_game_delays_by_15_minutes_whatever_the_wall_clock_does(self):
        for wall in (-7200, -120, 0):
            with self.subTest(wall=wall):
                self.setUp()
                _, run = self.closed()
                self.game()
                self.later(600)
                self.tick(run)                       # sees the game: the 15 minutes start
                self.later(450)
                self.tick(run)
                self.later(449, wall=449 + wall)
                self.tick(run)
                self.waits(run)
                self.later(1)
                self.tick(run)
                self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_game_wait_without_a_boot_clock_starts_again_when_the_clock_goes_back(self):
        self.ctx.boot = lambda: None
        _, run = self.closed()
        self.game()
        self.at(600)
        self.tick(run)
        self.at(300)                                 # set back: the 15 minutes count again from here
        self.tick(run)
        self.waits(run)
        self.assertEqual(json.loads(self.reach_file(run).read_bytes())["game_wait_start"], self.t0 + 300)
        self.put(self.close.check_in(run))           # the deadline had passed, and it stays so
        self.start()
        self.assertEqual(self.lines(run)[-1]["reason"], "check-in-refused")
        self.at(1199)
        self.tick(run)
        self.waits(run)
        self.at(1200)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_the_real_boot_clock_moves_and_names_its_boot(self):
        from zeus_root.ctx import boot_clock
        first, second = boot_clock(), boot_clock()
        self.assertEqual(first[0], second[0])
        self.assertGreater(len(first[0]), 30)
        self.assertGreaterEqual(second[1], first[1])
        self.assertIsNone(boot_clock("/nonexistent"))

    def test_a_restart_with_the_clock_behind(self):
        """A dead clock battery, or another system that sets local time: at most the full 10 minutes from the restart."""
        for how in ("boot", "tick"):
            with self.subTest(how):
                self.setUp()
                _, run = self.closed()
                self.boot.id, self.boot.t = "boot-two", 30.0
                self.at(-25200)
                self.assertEqual(reach.boot(self.ctx), 0) if how == "boot" else self.tick(run)
                self.waits(run)
                self.later(599)
                self.tick(run)
                self.waits(run)
                self.later(1)
                self.tick(run)
                self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_put_back_that_waited_for_a_game_goes_on_after_a_restart(self):
        _, run = self.closed()
        self.game()
        self.later(601)
        self.tick(run)
        self.boot.id, self.boot.t = "boot-two", 30.0
        self.at(-25200)
        self.assertEqual(reach.boot(self.ctx), 0)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_the_real_ctx_has_the_clock_and_the_pause(self):
        from zeus_root import ctx
        account = mock.Mock(pw_uid=990, gr_gid=990)
        with mock.patch("pwd.getpwnam", return_value=account), mock.patch("grp.getgrnam", return_value=account):
            c = ctx.Ctx.system()
        self.assertEqual((c.boot, c.fail_pause_s), (ctx.boot_clock, 10))
        self.assertAlmostEqual(c.boot()[1], time.clock_gettime(time.CLOCK_BOOTTIME), delta=5)


class OrderTest(ReachCase):
    """Two waits of one pair, which only a start that died can leave: the newest change comes off first, so what is left
    is the state from before both. PORTS says what the scripts did last."""

    def setUp(self):
        super().setUp()
        self.ports = self.ctx.lib / "ports"
        self.scripts(**{k + "_media_lan": "#!/bin/sh\necho ZEUS_STAGE=change\necho %s > %s\n" % (k, self.ports)
                        for k in ("close", "open")})

    def cut_off(self, phone, target, name):
        rec = phone.record()
        self.put(rec)
        real = getattr(target, name)

        def then_die(*args, **kwargs):
            real(*args, **kwargs)
            raise Killed(name)
        with mock.patch.object(target, name, then_die), self.assertRaises(Killed):
            runner.start(self.ctx)
        return self.run_of(rec)

    def test_review_superseded_close_must_never_reopen_ports(self):
        """A successful check-in for the second close must leave the ports closed even if supersession could not be saved."""
        for how in ("tick", "start", "boot"):
            with self.subTest(recovery=how):
                self.setUp()
                self.ports.write_text("open\n")
                _, older = self.closed()
                self.at(300)
                newer = self.cut_off(self.close, reach, "begin")
                self.assertEqual(self.ports.read_text(), "close\n")
                self.at(700)  # older due at 600, newer due at 900
                with mock.patch.object(reach, "_save", side_effect=OSError(28, "disk full")), \
                        mock.patch.object(logs, "_append", side_effect=OSError(28, "disk full")):
                    try:
                        if how == "tick":
                            reach.tick(self.ctx, older)
                        elif how == "boot":
                            reach.boot(self.ctx)
                        else:
                            runner.start(self.ctx)
                    except OSError as error:
                        self.assertEqual(error.errno, 28)  # reporting the error to the unit is fine
                during = self.ports.read_text().strip()
                self.put(self.close.check_in(newer))
                self.start()
                states = [logs.read_result(self.ctx, run)["state"] for run in (older, newer)]
                self.assertEqual((during, self.ports.read_text().strip(), states),
                                 ("close", "close", ["superseded", "done"]))
                self.assertEqual(reach.waiting(self.ctx), [])

    def test_the_newer_wait_stays_until_the_older_one_is_settled(self):
        """Closed, then opened; the opening is put back, so the ports are closed. The opening's wait is the only evidence that
        the closing may not be put back too, and here just the closing's cannot be written."""
        self.ports.write_text("open\n")
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.open, reach, "begin")
        real = reach._save

        def save(ctx, doc):
            if doc["run"] == older:
                raise OSError(28, "No space left on device")
            real(ctx, doc)
        self.at(2000)
        with mock.patch.object(reach, "_save", save), mock.patch.object(logs, "_append", side_effect=OSError(28, "full")), \
                self.assertRaises(OSError):
            runner.start(self.ctx)
        self.assertEqual(self.ports.read_text().strip(), "close")
        self.assertTrue(self.reach_file(newer).exists())
        self.start()
        self.assertEqual((self.ports.read_text().strip(), reach.waiting(self.ctx)), ("close", []))
        self.assertEqual([logs.read_result(self.ctx, r)["state"] for r in (older, newer)], ["superseded", "undone"])

    def test_a_wait_that_does_not_open(self):
        """Nobody knows whether it followed this one, so the put-back waits; but not for ever, the phone may be cut off."""
        self.ports.write_text("open\n")
        _, run = self.closed()
        other = "r" + "9" * 20
        self.reach_file(other).write_text("{}")
        real = reach._load

        def load(path):
            if path == self.reach_file(other):
                raise OSError(5, "Input/output error")
            return real(path)
        with mock.patch.object(reach, "_load", load):
            for t, setting in ((601, "close"), (899, "close"), (901, "open")):
                self.at(t)
                with self.assertRaises(OSError):
                    reach.tick(self.ctx, run)
                self.assertEqual(self.ports.read_text().strip(), setting, t)
            self.assertTrue(self.reach_file(run).exists())          # still evidence for the one nobody can read
            rec = self.close.record()                                # and no new change starts: its place would be a guess
            self.put(rec)
            with self.assertRaises(OSError):
                runner.start(self.ctx)
        self.assertEqual((self.ports.read_text().strip(), logs.read_result(self.ctx, self.run_of(rec))), ("open", None))

    def test_notes_are_root_s_and_go_with_their_wait(self):
        _, run = self.closed()
        note = self.ctx.run / "reach" / (run + ".json")
        self.ctx.boot = lambda: ("another-boot", 40.0)
        with mock.patch.object(state, "write_file", side_effect=OSError(28, "full")), self.assertRaises(OSError):
            reach.boot(self.ctx)                                     # neither disk nor memory takes it: it is asked again
        self.assertFalse(note.exists())
        real = state.write_file

        def full(path, *args, **kwargs):
            if path.parent == self.ctx.lib / "reach":
                raise OSError(28, "full")
            return real(path, *args, **kwargs)
        with mock.patch.object(state, "write_file", full):
            reach.boot(self.ctx)
        self.assertEqual((note.stat().st_mode & 0o777, note.parent.stat().st_mode & 0o777), (0o600, 0o700))
        self.at(601)
        self.tick(run)
        self.assertFalse(note.exists() or self.reach_file(run).exists())

    def test_a_check_in_counts_although_another_wait_does_not_open(self):
        self.ports.write_text("open\n")
        _, run = self.closed()
        other = "r" + "9" * 20
        self.reach_file(other).write_text("{}")
        real = reach._load

        def load(path):
            if path == self.reach_file(other):
                raise OSError(5, "Input/output error")
            return real(path)
        self.at(500)
        self.put(self.close.check_in(run)).rename(self.ctx.run / "inbox" / ("reach-" + run))       # as the gate names it
        late = self.open.record()
        self.put(late)
        with mock.patch.object(reach, "_load", load):
            with self.assertRaises(OSError):
                runner.start(self.ctx)
            self.assertEqual(logs.read_result(self.ctx, run)["state"], "done")
            self.at(3000)
            with self.assertRaises(OSError):
                reach.tick(self.ctx, run)
        self.assertEqual((self.ports.read_text().strip(), logs.read_result(self.ctx, self.run_of(late))), ("close", None))

    def test_no_check_in_for_what_is_decided_already(self):
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.close, reach, "begin")
        loaded = runner.load_or_problem(self.ctx)[0]
        self.assertFalse(reach.check_in(self.ctx, self.close.check_in(older), loaded))       # a newer one followed it
        reach.note_undone(self.ctx, newer, None)
        self.assertFalse(reach.check_in(self.ctx, self.close.check_in(newer), loaded))       # its undo ran
        self.assertTrue(self.reach_file(older).exists() and self.reach_file(newer).exists())

    def test_a_child_left_behind_does_not_keep_the_lock(self):
        self.scripts(close_media_lan="#!/bin/sh\nsleep 4 &\necho ZEUS_STAGE=change\n")
        began = time.monotonic()
        _, run = self.closed()
        self.tick(run)
        self.assertLess(time.monotonic() - began, 3)
        with state.lock(self.ctx):
            pass
        self.assertLess(time.monotonic() - began, 3)

    def test_review_short_stage_write_then_successful_parent_write(self):
        """Only the child has an eight-byte file limit. Its later setting change fits, as does the parent's probe."""
        import sys
        self.ports.write_text("open\n")
        self.scripts(close_media_lan=f"""#!{sys.executable}
import os
import resource
resource.setrlimit(resource.RLIMIT_FSIZE, (8, 8))
os.write(1, b'ZEUS_STAGE=change\\n')
with open({str(self.ports)!r}, 'w') as port:
    port.write('close\\n')
raise SystemExit(3)
""")
        rec, run = self.closed()
        res = self.result(rec)
        self.assertEqual((self.ports.read_text().strip(), res["state"], res["undo_ok"]),
                         ("open", "failed", True), f"script output: {self.script_log(run)!r}, result: {res['state']}")

    def test_review_unreadable_log_before_change_must_not_open_closed_ports(self):
        self.ports.write_text("close\n")
        self.scripts(close_media_lan="#!/bin/sh\nexit 2\n")
        rec = self.close.record()
        self.put(rec)
        log = runner.log_path(self.ctx, self.run_of(rec))
        real_open = open

        def unreadable(path, *args, **kwargs):
            if path == log:
                raise OSError(5, "read failed")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", unreadable):
            self.start()
        self.assertEqual((self.ports.read_text().strip(), self.result(rec)["state"]), ("close", "stopped"))

    def test_a_second_change_cut_off_in_its_script(self):
        for how in ("start", "boot", "tick of the older", "tick of the newer"):
            with self.subTest(how):
                self.setUp()
                _, a = self.closed()
                self.at(300)
                b = self.cut_off(self.open, runner, "run_entry")
                self.at(700)                                        # by now both are due
                if how == "start":
                    self.start()
                elif how == "boot":
                    self.assertEqual(reach.boot(self.ctx), 0)
                else:
                    for run in ((a, b) if "older" in how else (b, a)):
                        self.tick(run)
                self.assertEqual(self.ports.read_text(), "open\n")
                self.assertEqual([logs.read_result(self.ctx, x)["state"] for x in (a, b)], ["undone", "undone"])
                self.assertEqual(reach.waiting(self.ctx), [])

    def test_a_start_that_dies_before_it_supersedes(self):
        """The newer run's own wait is on disk by then; whoever comes next supersedes the older one."""
        for how in ("start", "boot", "tick"):
            with self.subTest(how):
                self.setUp()
                _, a = self.closed()
                self.at(300)
                b = self.cut_off(self.open, reach, "begin")
                self.at(700)
                if how == "tick":
                    self.tick(a)
                elif how == "boot":
                    self.assertEqual(reach.boot(self.ctx), 0)
                else:
                    self.start()
                self.assertEqual(logs.read_result(self.ctx, a)["state"], "superseded")
                self.waits(b)
                self.put(self.open.check_in(b))
                self.start()
                self.assertEqual((logs.read_result(self.ctx, b)["state"], self.ports.read_text()), ("done", "open\n"))

    def test_review_retry_must_not_reverse_an_older_restoration(self):
        """An interrupted open must come off before the older close, including across retries after ENOSPC."""
        self.ports.write_text("open\n")
        # Only the first undo of the interrupted open fails. Both original actions run normally.
        failed_once = self.ctx.lib / "first-undo-failed"
        self.scripts(close_media_lan=f"""#!/bin/sh
echo ZEUS_STAGE=change
case "$ZEUS_ROOT_RUN" in
    u*) if [ ! -f "{failed_once}" ]; then
            echo "$ZEUS_ROOT_RUN" > "{failed_once}"
            exit 3
        fi ;;
esac
echo close > "{self.ports}"
""")
        _, older = self.closed()
        self.assertEqual(self.ports.read_text(), "close\n")
        self.at(300)
        newer = self.cut_off(self.open, runner, "run_entry")
        self.assertEqual(self.ports.read_text(), "open\n")
        self.at(700)
        with mock.patch.object(reach, "_save", side_effect=OSError(28, "disk full")), \
                mock.patch.object(logs, "_append", side_effect=OSError(28, "disk full")):
            try:
                reach.tick(self.ctx, older)
            except OSError as error:
                self.assertEqual(error.errno, 28)
        self.assertEqual(failed_once.read_text().strip(), runner.undo_run_id(newer))
        # Room is available again. Either defer the dependent undo or preserve its already successful result.
        self.tick(newer)
        self.tick(older)
        self.assertEqual(reach.waiting(self.ctx), [])
        states = [logs.read_result(self.ctx, run)["state"] for run in (older, newer)]
        self.assertEqual(self.ports.read_text().strip(), "open", f"old/new results: {states}")
        self.assertEqual(states[0], "undone")

    def test_a_start_that_dies_before_it_says_waiting(self):
        """The script ended well, so nothing is half done: the phone can still check in."""
        run = self.cut_off(self.close, reach, "_write_wait")          # armed: put back
        self.start()
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")
        real = logs.write_result

        def die(ctx, run, **f):
            if f.get("state") == "waiting":
                raise Killed("before the result")
            return real(ctx, run, **f)
        self.at(300)
        rec = self.close.record()
        self.put(rec)
        with mock.patch.object(logs, "write_result", die), self.assertRaises(Killed):
            runner.start(self.ctx)
        self.start()
        self.waits(self.run_of(rec))
        self.put(self.close.check_in(self.run_of(rec)))
        self.start()
        self.assertEqual(self.result(rec)["state"], "done")


class TroubleTest(ReachCase):
    """What must not stop a put-back, and what must stop a change before it starts (Z3 review)."""

    def test_no_script_without_its_timer(self):
        real = self.ctx.cmd
        self.ctx.cmd = lambda argv, t: CmdResult(1, "", "") if argv[1:2] == ["start"] else real(argv, t)
        rec, run = self.closed()
        self.assertEqual((self.ran(), reach.waiting(self.ctx)), ([], []))
        self.assertEqual((self.line(rec)["outcome"], self.line(rec)["reason"]), ("stopped", "no-watch"))
        self.assertIn("Nothing ran", logs.read_result(self.ctx, run)["sentence"])
        self.assertEqual(self.kinds(), ["watcher-failed"])

    def test_no_script_when_the_wait_cannot_be_written(self):
        real = state.write_file

        def full(path, *args, **kwargs):
            if path.parent.name == "reach":
                raise OSError(28, "No space left on device")
            return real(path, *args, **kwargs)
        with mock.patch.object(state, "write_file", full):
            _, run = self.closed()
        self.assertEqual((self.ran(), logs.read_result(self.ctx, run)["state"]), ([], "stopped"))

    def test_nothing_the_gate_can_do_to_its_folders_holds_a_put_back(self):
        for how in ("start", "tick", "boot"):
            with self.subTest(how):
                self.setUp()
                _, run = self.closed()
                os.chmod(self.ctx.run / "inbox", 0o755)
                self.at(601)
                if how == "tick":
                    self.tick(run)
                elif how == "boot":
                    self.assertEqual(reach.boot(self.ctx), 0)
                else:
                    self.start()
                self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_log_that_cannot_be_opened(self):
        """A full disk: the undo runs without its log."""
        _, run = self.closed()
        os.mkdir(self.ctx.log / ("run-u%s.log" % run[1:]))         # an open that fails, for root too
        self.at(600)
        self.tick(run)
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["undo_ran"], res["undo_ok"]), ("undone", True, True))

    def test_lines_that_cannot_be_written(self):
        """The undo runs once, the page is told at once, and the lines follow when there is room again."""
        _, run = self.closed()
        self.at(600)
        with mock.patch.object(logs, "_append", side_effect=OSError(28, "No space left on device")):
            for _ in range(3):
                with self.assertRaises(OSError):
                    reach.tick(self.ctx, run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")
        self.assertEqual(self.script_log("u" + run[1:]).count("open u"), 1)
        self.tick(run)
        self.put_back_lines(run, "no check-in")
        self.assertEqual(self.script_log("u" + run[1:]).count("open u"), 1)
        self.assertEqual(self.kinds(), ["put-back"])

    def test_nothing_at_all_can_be_written_to_the_disk(self):
        """Not even the note that the undo ran: the result in /run still knows it, so it is not run at every tick."""
        full = OSError(28, "No space left on device")
        for armed in (False, True):
            with self.subTest(armed=armed):
                self.setUp()
                _, run = self.closed()
                if armed:
                    doc = json.loads(self.reach_file(run).read_bytes())
                    state.write_file(self.reach_file(run), canon.canonical(dict(doc, armed=True)), 0o600)
                self.at(600)
                with mock.patch.object(logs, "_append", side_effect=full), mock.patch.object(reach, "_save", side_effect=full):
                    for _ in range(4):
                        with self.assertRaises(OSError):
                            reach.tick(self.ctx, run)
                self.assertEqual(self.script_log("u" + run[1:]).count("open u"), 1)
                self.tick(run)
                self.assertFalse(self.reach_file(run).exists())
                self.assertEqual(self.script_log("u" + run[1:]).count("open u"), 1)
                self.assertEqual(len(self.lines(run) + self.lines("u" + run[1:])), 2)

    def test_an_undo_that_fails_on_a_full_disk_is_tried_again(self):
        """The full disk may be why it failed, and the phone may be cut off: not given up while nothing could be noted."""
        _, run = self.closed()
        self.at(600)
        full = OSError(28, "No space left on device")
        self.scripts(close_media_lan=CLOSE_SCRIPT, open_media_lan="#!/bin/sh\necho open $ZEUS_ROOT_RUN\nexit 3\n")
        with mock.patch.object(logs, "_append", side_effect=full), mock.patch.object(reach, "_save", side_effect=full):
            for _ in range(2):
                with self.assertRaises(OSError):
                    reach.tick(self.ctx, run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "failed")
        self.scripts(close_media_lan=CLOSE_SCRIPT, open_media_lan=OPEN_SCRIPT)
        self.tick(run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_a_run_whose_log_cannot_be_opened_never_started(self):
        """So there is nothing to put back, and the page is told so."""
        rec = self.close.record()
        run = self.run_of(rec)
        os.mkdir(self.ctx.log / ("run-%s.log" % run))
        self.put(rec)
        with self.assertRaises(OSError):
            runner.start(self.ctx)
        self.assertFalse(self.reach_file(run).exists())
        res = logs.read_result(self.ctx, run)
        self.assertEqual((res["state"], res["undo_ran"]), ("stopped", None))
        self.assertIn("Nothing ran", res["sentence"])
        self.assertEqual([(x["outcome"], x["reason"]) for x in self.lines(run)], [("stopped", "no-log")])
        self.start()
        self.assertEqual(self.ran(), [run])                       # the folder in the place of its log; no undo either

    def test_a_failed_change_is_undone_once_when_its_line_cannot_be_written(self):
        self.scripts(close_media_lan="#!/bin/sh\necho ZEUS_STAGE=change\nexit 1\n")
        self.close = Phone(self.ctx, action="close-media-lan")
        rec = self.close.record()
        run = self.run_of(rec)
        self.put(rec)
        with mock.patch.object(logs, "_append", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                runner.start(self.ctx)
        self.start()
        self.assertEqual(self.script_log("u" + run[1:]).count("open u"), 1)
        self.assertFalse(self.reach_file(run).exists())

    def test_a_failed_change_is_undone_whatever_happens_to_its_log(self):
        """Its output is read as it comes: neither a log that cannot be written nor one that cannot be read matters."""
        real_open, real_write = open, os.write

        def bad_open(path, *args, **kwargs):
            if "/run-r" in str(path) and str(path).endswith(".log"):
                raise OSError(5, "Input/output error")
            return real_open(path, *args, **kwargs)

        def bad_write(fd, data):
            if b"ZEUS_STAGE" in data:
                raise OSError(28, "No space left on device")
            return real_write(fd, data)
        for how in ("not read", "not written"):
            with self.subTest(how):
                self.setUp()
                self.scripts(close_media_lan="#!/bin/sh\necho ZEUS_STAGE=change\nexit 1\n", open_media_lan=OPEN_SCRIPT)
                self.close = Phone(self.ctx, action="close-media-lan")
                with mock.patch("builtins.open", bad_open) if how == "not read" else mock.patch.object(runner.os, "write", bad_write):
                    _, run = self.closed()
                res = logs.read_result(self.ctx, run)
                self.assertEqual((res["state"], res["undo_ran"], res["undo_ok"]), ("failed", True, True))

    def test_review_unwritable_boot_adoption_must_bound_the_wait(self):
        _, run = self.closed()
        self.at(60)
        (self.ctx.run / "results" / (run + ".json")).unlink()
        self.ctx.boot = lambda: ("second-boot", 10 + elapsed)
        elapsed = 0
        with mock.patch.object(reach, "_save", side_effect=OSError(28, "disk full")):
            reach.boot(self.ctx)
            for elapsed in range(60, 721, 60):
                self.at(60 + elapsed - (300 if elapsed >= 300 else 0))  # one wall correction
                reach.tick(self.ctx, run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone",
                         "still waiting after twelve minutes of boot time")

    def test_a_restart_with_a_full_disk_still_puts_back(self):
        """The new boot's clock cannot be noted, nor any line: the undo runs all the same, for every run that is due."""
        full = OSError(28, "No space left on device")
        for how in ("boot", "tick", "start"):
            for behind in (False, True):                       # the wall clock came back hours behind: only the boot clock counts
                with self.subTest(how, behind=behind):
                    self.setUp()
                    _, run = self.closed()
                    self.at(-7200 if behind else 700)
                    with mock.patch.object(reach, "_save", side_effect=full), mock.patch.object(logs, "_append", side_effect=full):
                        self.ctx.boot = lambda: ("another-boot", 40.0)
                        if behind:
                            self.assertEqual(reach.boot(self.ctx), 0)
                            self.waits(run)
                            self.ctx.boot = lambda: ("another-boot", 641.0)      # ten minutes after it was first seen
                        with self.assertRaises(OSError):
                            if how == "boot":
                                reach.boot(self.ctx)
                            elif how == "tick":
                                reach.tick(self.ctx, run)
                            else:
                                runner.start(self.ctx)
                    self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")

    def test_one_put_back_that_cannot_be_written_holds_no_other_up(self):
        docs = []
        _, run = self.closed()
        doc = json.loads(self.reach_file(run).read_bytes())
        for i in range(2):                                     # two waits that are not a pair of each other
            other = "r" + str(i + 1) * 20
            docs.append(other)
            state.write_file(self.reach_file(other), canon.canonical(dict(doc, run=other, n=doc["n"] + i + 1, armed=True,
                                                                          pending=dict(doc["pending"], run=other))), 0o600)
        with mock.patch.object(logs, "_append", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                reach.boot(self.ctx)
        for other in docs:
            self.assertEqual(logs.read_result(self.ctx, other)["state"], "undone", other)

    def test_results_after_a_restart_name_their_action(self):
        for how, word in (("put back", "undone"), ("kept", "done")):
            with self.subTest(how):
                self.setUp()
                _, run = self.closed()
                (self.ctx.run / "results" / (run + ".json")).unlink()
                if how == "kept":
                    self.put(self.close.check_in(run))
                else:
                    self.at(700)
                self.start()
                res = logs.read_result(self.ctx, run)
                self.assertEqual((res["state"], res["action"]), (word, "close-media-lan"))

    def test_an_old_flood_does_not_pause_for_ever(self):
        """Nothing empties the quarantine before a restart, so only what came within the hour counts."""
        from zeus_root import take
        for i in range(201):
            (self.ctx.run / "quarantine" / ("q%d" % i)).write_bytes(b"")
        self.assertEqual(take.quarantine_count(self.ctx), 201)
        with mock.patch.object(take.time, "time", return_value=time.time() + 3700):
            self.assertEqual(take.quarantine_count(self.ctx), 0)

    def test_a_root_side_that_fails_is_heard(self):
        from zeus_root import cli
        (self.ctx.lib / "opened.json").write_text("{")
        self.put(b"x")
        with mock.patch.object(cli, "_say"):
            for _ in range(3):
                self.assertEqual(cli.main(["run"], self.ctx), 1)
        self.assertEqual(self.kinds(), ["watcher-failed"])


if __name__ == "__main__":
    unittest.main()
