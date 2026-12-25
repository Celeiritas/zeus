"""tests/page/server.py - what stands behind the key page in its browser test: the real gate on a real socket file, the
real runner and real scripts, on temporary folders. Reads one JSON command per line, answers one JSON line each.
(run by tests/page/page.test.mjs, with python3 -u)
"""
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(REPO), str(REPO / "root")]

from tests import root_support as rs                                   # noqa: E402
from zeus_root import config, enroll, logs, reach, runner, state      # noqa: E402
from zeus_root_gate import store                                     # noqa: E402

PLACES = {"{{SERVER}}": "the server"}


class Server:
    def __init__(self, tmp):
        self.ctx = ctx = rs.make_ctx(tmp, script_limit_s=20, undo_limit_s=10, lock_wait_s=5)
        self.skew, self.root_on = 0.0, True
        ctx.now = lambda: time.time() + self.skew

        def words(doc):
            for e in doc["actions"]:
                for k in ("title", "sheet", "button"):
                    for a, b in PLACES.items():
                        e[k] = e[k].replace(a, b)
                e["changes"] = [[re.sub(r"\{\{SERVER\}\}", "the server", x) for x in row] for row in e["changes"]]
                e["min_gap_s"], e["max_per_day"] = 0, 100
        rs.install_list(ctx, words)
        self.cfg = rs.install_config(ctx)
        self.bodies = {}
        rs.good_tree(ctx)
        rs.serve_ok(ctx, self.cfg)
        rs.tailnet(ctx, {rs.PHONE_IP: rs.whois()})
        folder = Path(tmp) / "gate"
        folder.mkdir()
        self.store = folder
        self.gate = rs.GateServer(ctx, folder)
        self.answers, self.answered, self.said, self.enrolled = [], threading.Event(), [], None
        threading.Thread(target=self.root, daemon=True).start()

    def root(self):
        """The path unit and the timers: a start whenever the inbox holds something, a tick for each wait."""
        while True:
            if self.root_on:
                if os.listdir(self.ctx.run / "inbox"):
                    runner.start(self.ctx)
                for run in reach._names(self.ctx):
                    reach.tick(self.ctx, run)
            time.sleep(0.1)

    # --- commands ---------------------------------------------------------------------------------------------------
    def do_hello(self):
        return {"socket": self.gate.path, "list": str(self.ctx.etc / "actions.json")}

    def do_script(self, action, body):
        """Give an action another script. The list changes with it, as an install does it."""
        doc = json.loads((self.ctx.etc / "actions.json").read_bytes())
        import hashlib
        for e in doc["actions"]:
            if e["id"] == action:
                data = ("#!/bin/sh\n" + body + "\n").encode()
                path = self.ctx.libexec / "actions" / e["script"]
                path.write_bytes(data)
                os.chmod(path, 0o755)
                e["sha256"] = hashlib.sha256(data).hexdigest()
        state.write_file(self.ctx.etc / "actions.json", json.dumps(doc, ensure_ascii=False).encode(), 0o644)
        return True

    def do_root(self, on):
        self.root_on = on
        return True

    def do_forward(self, seconds):
        self.skew += seconds
        return True

    def do_pause(self, on):
        with state.lock(self.ctx):
            state.set_pause(self.ctx, None, "test") if on else state.clear_pause(self.ctx)
        return True

    def do_forget_tries(self):
        """The limit of 10 tries in 10 minutes starts anew. Only that: the last exp of the phone stays, as in a real gate, or
        two tries within one second would get the same one and the page would refuse the second as an older try."""
        with store.Store(self.store, self.ctx.now).change() as doc:
            doc["begins"] = {}
        return True

    def do_enroll(self):
        """zeus-root enroll in a thread; its questions wait for do_answer."""
        self.said, self.enrolled = [], None

        def ask(prompt):
            self.said.append("ASK " + prompt)
            while not self.answers:
                time.sleep(0.05)
            return self.answers.pop(0)
        self.ctx.ask = ask

        def go():
            try:
                self.enrolled = enroll.enroll(self.ctx, [], self.said.append)
            except enroll.NoSitting as e:
                self.enrolled = str(e)
        threading.Thread(target=go, daemon=True).start()
        return True

    def do_answer(self, text):
        self.answers.append(text)
        return True

    def do_desk(self):
        return {"said": self.said, "enrolled": self.enrolled}

    def do_waiting(self):
        """The runs that wait for a check-in. Their file is there before the script starts; the wait is what the result says."""
        found = []
        for run in reach._names(self.ctx):
            res = logs.read_result(self.ctx, run)
            if res is not None and res["state"] == "waiting":
                found.append(run)
        return found

    def do_lines(self):
        return [x for _, _, x, _ in logs.iter_run_lines(self.ctx)]

    def do_keys(self):
        return [{"ref": k.ref, "action": k.action, "words": k.words} for k in config.load_keys(self.ctx).values()]


with tempfile.TemporaryDirectory() as tmp:
    server = Server(tmp)
    for line in sys.stdin:
        cmd = json.loads(line)
        try:
            out = {"ok": getattr(server, "do_" + cmd.pop("do"))(**cmd)}
        except Exception as e:
            out = {"error": repr(e)}
        print(json.dumps(out), flush=True)
    server.gate.close()
