"""Run with the repo on PYTHONPATH. All scripts and port settings live in temporary fixtures."""
import os
import time
from unittest import mock
from tests import test_root_reach as fixtures
from zeus_root import logs, reach, runner

FULL = OSError(28, "disk full")


class ThirdRoot(fixtures.ReachCase):
    cut_off = fixtures.OrderTest.cut_off

    def setUp(self):
        super().setUp()
        self.ports = self.ctx.lib / "ports"
        self.ports.write_text("open\n")
        self.scripts(**{k + "_media_lan": f"#!/bin/sh\necho ZEUS_STAGE=change\necho {k} > {self.ports}\n"
                        for k in ("close", "open")})

    def restart_behind(self):
        _, run = self.closed()
        (self.ctx.run / "results" / (run + ".json")).unlink()
        self.elapsed = 10
        self.ctx.boot = lambda: ("second-boot", self.elapsed)
        self.at(-7200 + self.elapsed)
        with mock.patch.object(reach, "_save", side_effect=FULL):
            self.assertEqual(reach.boot(self.ctx), 0)
        self.waits(run)
        return run

    def test_space_back_does_not_extend_boot_deadline(self):
        run = self.restart_behind()
        for self.elapsed in range(70, 601, 60):
            self.at(-7200 + self.elapsed)
            with mock.patch.object(reach, "_save", side_effect=FULL):
                self.tick(run)
        self.elapsed = 630
        self.at(-7200 + self.elapsed)
        self.tick(run)
        self.assertEqual((self.ports.read_text().strip(), logs.read_result(self.ctx, run)["state"]), ("open", "undone"))

    def test_queued_check_in_cannot_keep_an_already_undone_change(self):
        run = self.restart_behind()
        self.elapsed = 650
        self.at(-7200 + self.elapsed)
        self.put(self.close.check_in(run))  # waiting result still visible when record queued
        with mock.patch.object(reach, "_save", side_effect=FULL), mock.patch.object(logs, "_append", side_effect=FULL):
            with self.assertRaises(OSError):
                reach.tick(self.ctx, run)
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "undone")
        self.start()
        self.assertEqual((self.ports.read_text().strip(), logs.read_result(self.ctx, run)["state"]),
                         ("open", "undone"))

    def test_old_wait_unreadable_for_one_tick(self):
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.open, reach, "begin")
        self.at(1000)
        real = reach._load
        def read(path):
            if path == self.reach_file(older):
                raise OSError(5, "temporary read error")
            return real(path)
        with mock.patch.object(reach, "_load", read):
            try:
                reach.tick(self.ctx, newer)
            except OSError:
                pass  # signalling the problem is fine
        self.start()
        self.assertEqual((self.ports.read_text().strip(), logs.read_result(self.ctx, older)["state"],
                          logs.read_result(self.ctx, newer)["state"]), ("close", "superseded", "undone"))

    def test_skipped_undo_is_not_a_successful_script(self):
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.open, runner, "run_entry")
        self.at(700)
        # A changed undo script cannot start. The other script is intact.
        self.script_file("close-media-lan").write_text("#!/bin/sh\nexit 3\n")
        with mock.patch.object(reach, "_save", side_effect=FULL), mock.patch.object(logs, "_append", side_effect=FULL):
            with self.assertRaises(OSError):
                reach.tick(self.ctx, older)
        result = logs.read_result(self.ctx, newer)
        self.assertEqual((result["undo_ran"], result["undo_ok"]), (False, False))
        self.assertEqual(logs.read_result(self.ctx, older)["state"], "undone")
        self.tick(newer)
        self.tick(older)
        self.assertEqual(self.ports.read_text().strip(), "open")
        result = logs.read_result(self.ctx, newer)
        lines = self.lines(runner.undo_run_id(newer))
        self.assertFalse(result["undo_ran"] or result["undo_ok"] or any(x["undo_ran"] for x in lines),
                         (result, lines))

    def test_check_in_survives_failure_to_save_only_superseded_wait(self):
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.close, reach, "begin")
        real = reach._save
        def save(ctx, doc):
            if doc["run"] == older:
                raise OSError(5, "only the old wait is unwritable")
            return real(ctx, doc)
        self.at(400)
        self.put(self.close.check_in(newer))
        with mock.patch.object(reach, "_save", save):
            for t in (400, 500, 800):
                self.at(t)
                try:
                    runner.start(self.ctx)
                except OSError:
                    pass
        self.at(901)
        self.start()
        self.assertEqual((self.ports.read_text().strip(), logs.read_result(self.ctx, newer)["state"]), ("close", "done"))

    def test_slow_log_cannot_let_script_run_past_its_limit(self):
        self.scripts(close_media_lan=f"""#!/bin/sh
echo before
sleep 0.55
echo ZEUS_STAGE=change
echo close > {self.ports}
""")
        real = os.write
        def slow(fd, data):
            if data == b"before\n":
                time.sleep(0.95)
            return real(fd, data)
        entry = runner.load_or_problem(self.ctx)[0].actions["close-media-lan"]
        run = "r" + "1" * 20
        with mock.patch.object(os, "write", slow):
            out = runner.run_entry(self.ctx, entry, run, 0.25, runner.log_path(self.ctx, run))
        self.assertEqual((out.timed_out, self.ports.read_text().strip()), (True, "open"), out)

    def test_success_before_newer_change_cannot_count_as_its_undo(self):
        self.elapsed = 0
        self.ctx.boot = lambda: ("one-boot", self.elapsed)
        _, older = self.closed()
        self.elapsed = 300
        self.at(700)  # wall temporarily ahead, so the first wait has expired
        with mock.patch.object(reach, "_save", side_effect=FULL), mock.patch.object(logs, "_append", side_effect=FULL):
            with self.assertRaises(OSError):
                reach.tick(self.ctx, older)
        self.assertEqual((self.ports.read_text().strip(), logs.read_result(self.ctx, older)["state"]), ("open", "undone"))
        self.elapsed = 310
        self.at(310)  # clock corrected and space available
        newer = self.cut_off(self.close, runner, "run_entry")
        self.assertEqual(self.ports.read_text().strip(), "close")
        self.tick(newer)
        self.elapsed = 750
        self.at(750)
        self.tick(older)
        self.assertEqual(self.ports.read_text().strip(), "open",
                         [logs.read_result(self.ctx, r)["state"] for r in (older, newer)])

    def test_supersession_known_at_sweep_must_survive_a_later_read_error(self):
        _, older = self.closed()
        self.at(300)
        newer = self.cut_off(self.close, reach, "begin")
        self.at(700)
        real = reach._load
        reads = 0
        def read(path):
            nonlocal reads
            if path == self.reach_file(newer):
                reads += 1
                if reads > 1:  # _sweep saw both, then storage became unavailable
                    raise OSError(5, "temporary read error")
            return real(path)
        with mock.patch.object(reach, "_load", read), mock.patch.object(reach, "_save", side_effect=FULL):
            try:
                reach.tick(self.ctx, older)
            except OSError:
                pass
        self.put(self.close.check_in(newer))
        self.start()
        self.assertEqual((self.ports.read_text().strip(), logs.read_result(self.ctx, newer)["state"]),
                         ("close", "done"))
