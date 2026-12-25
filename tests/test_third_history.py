"""Exercise the real history socket with root's append and result writers."""
from tests.test_root_gate import GateCase
from zeus_root import logs


class ThirdHistory(GateCase):
    action = "close-media-lan"

    def record(self, i, ok, *, logged=True):
        run = "r%020x" % i
        if ok:
            logs.append_run(self.ctx, dict(run=run, action=self.action, outcome="done", reach="kept"))
            logs.write_result(self.ctx, run, action=self.action, state="done")
        else:
            fields = dict(action=self.action, undo_ran=True, undo_ok=False)
            logs.write_result(self.ctx, run, state="failed", **fields)
            if logged:
                logs.append_run(self.ctx, dict(run=run, outcome="failed", **fields))

    def unresolved(self):
        return self.ok(self.gate.call("history"))["unsolved"]

    def test_backstep_must_not_hide_later_failure(self):
        self.record(1, True)
        self.ctx.now.t -= 900
        self.record(2, False)
        self.assertEqual(self.unresolved(), [self.action])

    def test_backstep_must_not_revive_old_failure(self):
        self.record(1, False)
        self.ctx.now.t -= 900
        self.record(2, True)
        self.assertEqual(self.unresolved(), [])

    def test_backstep_with_only_a_result(self):
        self.record(1, True)
        self.ctx.now.t -= 900
        self.record(2, False, logged=False)
        self.assertEqual(self.unresolved(), [self.action])

    def test_only_a_line_with_an_end_speaks_for_a_result(self):
        """A second handing-over of the same try is refused with the same run id; its line says nothing about the setting."""
        self.record(1, False, logged=False)
        logs.append_run(self.ctx, dict(run="r%020x" % 1, action=self.action, outcome="refused", reason="used-nonce"))
        self.assertEqual(self.unresolved(), [self.action])
