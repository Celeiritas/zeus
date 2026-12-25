"""What a skeptic found in the repairs of the third outside review: another wait's file does not open or does not parse, a disk
that takes nothing at all, and a kill between two steps. Always the simulated setting beside results and lines."""
import json
import os
from unittest import mock
from tests.test_third_root import FULL, ThirdRoot
from zeus_root import canon, logs, reach, runner, state


class FourthRoot(ThirdRoot):
    def unreadable(self, *runs):
        real = reach._load

        def load(path):
            if path in [self.reach_file(r) for r in runs]:
                raise OSError(5, "Input/output error")
            return real(path)
        return mock.patch.object(reach, "_load", load)

    def tried(self, fn, *args):
        try:
            return fn(*args)
        except (OSError, state.Broken):
            return None

    def state_of(self, run):
        return logs.read_result(self.ctx, run)["state"]

    def setting(self):
        return self.ports.read_text().strip()

    def test_a_crash_is_put_back_at_once_beside_an_unreadable_wait(self):
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.open, runner, "run_entry")
        self.at(360)
        with self.unreadable(older):
            self.tried(reach.tick, self.ctx, newer)
        self.assertEqual((self.setting(), self.state_of(newer)), ("close", "undone"))

    def test_one_message_for_one_put_back(self):
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.close, reach, "begin")
        with self.unreadable(older):
            for t in range(1300, 1900, 60):
                self.at(t)
                self.tried(reach.tick, self.ctx, newer)
            self.assertEqual(self.kinds().count("put-back"), 1)
        self.tick(newer)
        self.assertEqual((self.kinds().count("put-back"), len(self.lines(newer))), (1, 1))

    def test_a_check_in_counts_on_a_disk_that_takes_nothing(self):
        _, run = self.closed()
        late = self.open.record()
        real = state.write_file

        def full(path, *args, **kwargs):
            if str(path).startswith(str(self.ctx.lib)):
                raise FULL
            return real(path, *args, **kwargs)
        self.at(100)
        self.put(self.close.check_in(run))
        self.put(late)
        with mock.patch.object(state, "write_file", full), mock.patch.object(logs, "_append", side_effect=FULL):
            for _ in range(2):
                self.tried(runner.start, self.ctx)
        self.at(601)
        self.tried(reach.tick, self.ctx, run)
        self.assertEqual((self.setting(), self.state_of(run)), ("close", "done"))
        self.assertIsNone(logs.read_result(self.ctx, self.run_of(late)))          # but no change starts past the hourly cap

    def test_a_decision_on_disk_wins_over_an_older_note(self):
        """Killed between the reach file's rename and the end of the note."""
        _, run = self.closed()
        self.ctx.boot = lambda: ("second-boot", 40.0)
        with mock.patch.object(reach, "_save", side_effect=FULL):
            reach.boot(self.ctx)
        self.assertTrue((self.ctx.run / "reach" / (run + ".json")).exists())
        doc = json.loads(self.reach_file(run).read_bytes())
        self.reach_file(run).write_bytes(canon.canonical(dict(doc, final="kept")) + b"\n")
        self.at(5000)
        self.tick(run)
        self.assertEqual((self.setting(), self.state_of(run)), ("close", "done"))

    def test_a_newer_change_that_did_not_open_is_covered_too(self):
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.open, runner, "run_entry")
        self.at(1000)
        with self.unreadable(newer):
            self.tried(reach.tick, self.ctx, older)
        self.assertEqual(self.setting(), "open")
        self.start()
        self.assertEqual((self.setting(), self.state_of(older), self.state_of(newer)), ("open", "undone", "undone"))
        self.assertFalse(logs.read_result(self.ctx, newer)["undo_ran"])

    def test_a_wait_that_does_not_parse(self):
        """No new change, but the check-in of another run counts, and the owner is told, once an hour."""
        _, run = self.closed()
        other = "r" + "9" * 20
        self.reach_file(other).write_text("{")
        late = self.open.record()
        self.put(late)
        for t in (100, 160, 220):
            self.at(t)
            self.put(self.close.check_in(run)).rename(self.ctx.run / "inbox" / ("reach-" + run))
            with self.assertRaises(state.Broken):
                runner.start(self.ctx)
        self.at(700)
        self.tried(reach.tick, self.ctx, run)
        self.assertEqual((self.setting(), self.state_of(run)), ("close", "done"))
        self.assertIsNone(logs.read_result(self.ctx, self.run_of(late)))
        said = [a for a in self.attention() if other in a["sentence"]]
        self.assertEqual(len(said), 1)


for _name in [n for n in dir(FourthRoot) if n.startswith("test_") and n in vars(ThirdRoot)]:
    setattr(FourthRoot, _name, None)                       # they run in their own file
del ThirdRoot
