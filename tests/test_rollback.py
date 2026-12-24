"""Failed deploys and rolling back (docs/design.md §6; issue #9): a build failure holds with nothing changed, an install
failure puts the previous approved commit back, a double failure alerts with both versions, and `zeus rollback` by hand
goes one step back on the stack (refused when there is nothing to go back to). Built on the deploy tests' fixtures:
the fixture script writes a marker as its "install", and FAKE_DEPLOY_ONLY makes only one version fail."""
import gc
import io
import json
import os
import threading
import time
from datetime import timedelta
from unittest import mock

from zeus import approve, commands, deploy, log, queue, rollback, verify
from tests.test_approve import IP, USER
from tests.test_deploy import DeployBase
from tests.test_queue import NOW, git

PHONE_IP = "203.0.113.7"
OWNER = "owner@" + "example.com"


class RollbackTest(DeployBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"ZEUS_FAKE_JANUS_NODES": json.dumps({PHONE_IP: ["phone", OWNER],
                                                                                IP: ["phone", USER]})})
        env.start()
        self.addCleanup(env.stop)

    def live(self, *versions):
        """Deploy each version in turn; returns their shas."""
        shas = []
        for v in versions:
            sha, rec = self.approved(v)
            self.assertEqual(self.deploy(rec["id"]), 0, self.out)
            shas.append(sha)
        return shas

    def state(self):
        return json.loads((self.data / "state" / "you--app.json").read_text())

    def ssh(self):
        return approve.caller(None, None, env={"SSH_CONNECTION": "%s 50000 192.0.2.10 22" % PHONE_IP})

    def roll(self, answer="yes\n", sha=None, who=None, now=None):
        self.out = []
        confirm = (lambda live, prev: rollback.ask(live, prev, read=io.StringIO(answer).readline, write=lambda t: None))
        return rollback.rollback(self.store, self.cfg, "app", who or self.ssh(), sha=sha, now=now or NOW + timedelta(hours=1),
                                 out=self.out.append, confirm=confirm if (who or self.ssh()).via == "ssh" else None)

    def rollback_record(self):
        recs = [r for r in self.store.history() if r.get("action") == "rollback"]
        recs += [json.loads(p.read_text()) for p in self.store.queue.glob("*.json")]
        return [r for r in recs if r.get("action") == "rollback"][0]

    # hold vs rollback
    def test_a_build_failure_holds_and_the_marker_is_untouched(self):
        first, = self.live("4.9.0")
        sha, rec = self.approved("4.9.1")
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-build"}):
            self.assertEqual(self.deploy(rec["id"]), 1)
        got = self.store.read(rec["id"])
        self.assertEqual(got["state"], "failed")
        self.assertFalse(got["deploy"]["install_stage"])
        self.assertEqual(self.marker.read_text().split()[0], first, "the install never ran: 4.9.0 is still what runs")
        self.assertEqual(self.state()["deployed"]["sha"], first)
        self.assertNotIn("putting back", self.runlog(rec["id"]))
        self.assertIn("failed before the install began, so nothing was changed; holding", self.runlog(rec["id"]))
        self.assertIn("app 4.9.1 failed before the install; nothing was changed", json.loads(self.alert.read_text())["message"])

    def test_an_install_failure_puts_the_previous_back(self):
        first, = self.live("4.9.0")
        sha, rec = self.approved("4.9.1")
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-install", "FAKE_DEPLOY_ONLY": "4.9.1"}):
            self.assertEqual(self.deploy(rec["id"]), 1)
        got = self.store.read(rec["id"])
        self.assertEqual(got["state"], "rolled-back")
        self.assertEqual(got["reason"], "scripts/deploy.sh exited 4 after the install had begun; 4.9.0 was put back and is healthy.")
        self.assertEqual(got["deploy"]["restored"], {"sha": first, "version": "4.9.0"})
        self.assertEqual(self.marker.read_text().split(), [first, rec["id"], sha, "4.9.0"], "the marker shows the previous sha")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.clone), first)
        st = self.state()
        self.assertEqual(st["deployed"]["sha"], first, "the failed commit never became deployed")
        text = self.runlog(rec["id"])
        self.assertIn("failed after the install had begun: scripts/deploy.sh exited 4", text)
        self.assertIn("putting back 4.9.0 (%s), the commit that was live before this run, because the install of 4.9.1 "
                      "had begun" % first[:7], text)
        self.assertIn("rolled back: you/app 4.9.0 runs again", text)
        self.assertEqual([e["outcome"] for _, _, e in log.entries(self.store, kind="deploys")], ["deployed", "rolled-back"])
        self.assertIn("app 4.9.1 failed and 4.9.0 was put back", json.loads(self.alert.read_text())["message"])

    def test_a_timeout_and_a_health_failure_also_roll_back(self):
        first, = self.live("4.9.0")
        sha, rec = self.approved("4.9.1")
        self.cfg.deploy_timeout_s = 1
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "hang", "FAKE_DEPLOY_ONLY": "4.9.1"}):
            self.deploy(rec["id"])
        self.assertEqual(self.store.read(rec["id"])["state"], "rolled-back")
        self.cfg.deploy_timeout_s = 20
        sha, rec = self.approved("4.9.2")
        real = deploy.health_once

        def health(shape, value, want):          # 4.9.2 never comes up; 4.9.0 does
            return "not up" if want == "4.9.2" else real(shape, value, want)
        with mock.patch.object(deploy, "health_once", health):
            self.deploy(rec["id"])
        got = self.store.read(rec["id"])
        self.assertEqual(got["state"], "rolled-back")
        self.assertTrue(got["reason"].startswith("the health check did not pass in 2 s: not up"), got["reason"])
        self.assertEqual(self.marker.read_text().split()[0], first)

    def test_a_double_failure_alerts_with_both_versions(self):
        first, = self.live("4.9.0")
        sha, rec = self.approved("4.9.1")
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-install"}):
            self.assertEqual(self.deploy(rec["id"]), 1)
        got = self.store.read(rec["id"])
        self.assertEqual(got["state"], "failed")
        self.assertEqual(got["reason"], "scripts/deploy.sh exited 4 after the install had begun; 4.9.1 failed and 4.9.0 "
                                        "could not be restored.")
        alert = json.loads(self.alert.read_text())
        self.assertEqual(alert["message"], "app 4.9.1 failed and 4.9.0 could not be restored")
        self.assertEqual(alert["link"], "throne")
        self.assertIn("putting back 4.9.0 failed too", self.runlog(rec["id"]))
        self.assertIn("Nothing more is tried", self.runlog(rec["id"]))
        self.assertEqual(self.state()["deployed"]["sha"], first)

    def test_never_retried(self):
        first, = self.live("4.9.0")
        sha, rec = self.approved("4.9.1")
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-install"}):
            self.deploy(rec["id"])
        self.assertEqual(self.deploy(rec["id"]), 1)
        self.assertIn("is failed, not approved; nothing was run", self.out[0])
        self.assertEqual(len(self.runs()), 2, "systemd-run was started only by the two approvals")

    # the same commit once more (zeus request --again)
    def again(self, now=NOW + timedelta(minutes=5)):
        rec = commands.request(self.store, self.cfg, "you/app", now=now, out=self.out.append, again=True)
        self.assertEqual(self.approve(rec["id"], rec["sha"], now=now + timedelta(minutes=1)), 0, self.out)
        return rec["id"]

    def test_a_failed_install_again_puts_the_version_before_it_back(self):
        first, second = self.live("4.9.0", "4.10.0")
        by = self.state()["previous"]["approval"]
        rid = self.again()
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-install", "FAKE_DEPLOY_ONLY": "4.10.0"}):
            self.assertEqual(self.deploy(rid), 1)
        got = self.store.read(rid)
        self.assertEqual((got["state"], got["deploy"]["restored"]), ("rolled-back", {"sha": first, "version": "4.9.0"}))
        self.assertEqual(self.marker.read_text().split(), [first, rid, second, "4.9.0"])
        self.assertIn("app 4.10.0 failed and 4.9.0 was put back", json.loads(self.alert.read_text())["message"])
        self.assertIn("putting back 4.9.0 (%s), the version before it, because the install of 4.10.0 had begun" % first[:7], self.runlog(rid))
        st = self.state()
        self.assertEqual((st["deployed"]["sha"], st["previous"], st["history"]), (first, None, []), "4.9.0 is what runs now")
        self.assertEqual((st["deployed"]["id"], st["deployed"]["approval"]), (rid, by), "and who approved 4.9.0 is still said")

    def test_a_failed_install_again_that_cannot_be_put_back_names_the_version(self):
        first, second = self.live("4.9.0", "4.10.0")
        rid = self.again()
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-install"}):
            self.assertEqual(self.deploy(rid), 1)
        self.assertEqual(json.loads(self.alert.read_text())["message"], "app 4.10.0 failed and 4.9.0 could not be restored")
        self.assertEqual((self.state()["deployed"]["sha"], self.state()["previous"]["sha"]), (second, first), "Roll back still offers 4.9.0")

    def test_a_failed_install_again_of_the_only_version_has_nothing_to_put_back(self):
        self.live("4.9.0")
        rid = self.again()
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-install"}):
            self.assertEqual(self.deploy(rid), 1)
        self.assertEqual(json.loads(self.alert.read_text())["message"], "app 4.9.0 failed and there is no earlier approved commit to put back")

    def test_install_again_is_refused_while_the_same_version_from_another_commit_deploys(self):
        first, = self.live("4.9.0")
        second, rec = self.approved("4.9.0")
        now = queue.now_local()                                # approve notes the start by the real clock
        self.assertIsNone(commands.request(self.store, self.cfg, "you/app", now=now, out=self.out.append, again=True))
        self.assertIn("Zeus is deploying app 4.9.0 now", self.out[-1])
        self.assertEqual(self.deploy(rec["id"]), 0, self.out)
        self.assertEqual(self.store.pending(), [], "no card that would put the older commit back")

    # what is on disk after a deploy that did not end well (state/<repo>.unfinished)
    def installed(self, sha):
        """Would a request for sha be refused as already installed? The program always answers 4.9.0."""
        repo = self.cfg.repos["you/app"]
        with mock.patch.object(deploy, "check_health_config", lambda r: ("http", "x")), \
             mock.patch.object(deploy, "http_answer", lambda url: (200, {"version": "4.9.0"})):
            return deploy.installed(self.store, repo, sha)

    def test_already_installed_is_in_doubt_after_a_deploy_that_could_not_be_put_back(self):
        first, = self.live("4.9.0")
        self.assertTrue(self.installed(first))
        second, rec = self.approved("4.9.0")
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-install"}):
            self.deploy(rec["id"])
        self.assertEqual(self.state()["deployed"]["sha"], first)
        self.assertFalse(self.installed(first), "the other commit's files may be there: ask")
        third, rec = self.approved("4.9.0")
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-build"}):
            self.deploy(rec["id"])
        self.assertFalse(self.installed(first), "a later deploy that changed nothing does not settle it")
        rid = self.again()
        self.assertEqual(self.deploy(rid), 0, self.out)
        self.assertTrue(self.installed(first))

    def test_a_failure_that_changed_nothing_or_was_put_back_leaves_no_doubt(self):
        first, = self.live("4.9.0")
        for fail, only in (("fail-build", ""), ("fail-install", "4.9.1")):
            sha, rec = self.approved("4.9.1")
            with mock.patch.dict(os.environ, {"FAKE_DEPLOY": fail, "FAKE_DEPLOY_ONLY": only}):
                self.assertEqual(self.deploy(rec["id"]), 1)
            self.assertTrue(self.installed(first), fail)

    def test_already_installed_is_in_doubt_after_a_deploy_that_was_cut_off(self):
        first, = self.live("4.9.0")
        sha, rec = self.approved("4.9.0")
        with mock.patch.object(deploy, "run_script", side_effect=SystemExit("power cut")), self.assertRaises(SystemExit):
            self.deploy(rec["id"])
        gc.collect()                                           # Windows: the run log is still open in the killed run
        self.assertFalse(self.installed(first))

    def test_a_note_that_cannot_be_read_means_ask_and_one_that_cannot_be_made_stops_the_deploy(self):
        first, = self.live("4.9.0")
        with mock.patch.object(deploy.os, "lstat", side_effect=PermissionError(13, "denied")):
            self.assertFalse(self.installed(first))
        (self.data / "state" / "you--app.unfinished").mkdir()              # nothing Zeus made; still a doubt
        self.assertFalse(self.installed(first))
        (self.data / "state" / "you--app.unfinished").rmdir()
        sha, rec = self.approved("4.9.1")
        with mock.patch.object(deploy.os, "open", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(self.deploy(rec["id"]), 1)
        self.assertIn("No space left on device", self.store.read(rec["id"])["reason"])
        self.assertEqual(self.marker.read_text().split()[0], first, "nothing was run")

    def test_a_broken_state_file_does_not_stop_a_deploy(self):
        self.live("4.9.0")
        sha, rec = self.approved("4.9.1")
        (self.data / "state" / "you--app.json").write_text("[1]")
        self.assertEqual(self.deploy(rec["id"]), 0, self.out)
        self.assertEqual((self.store.read(rec["id"])["state"], self.state()["deployed"]["sha"]), ("deployed", sha))

    # a no after the yes, before the run began
    def no(self, rid):
        return commands.decline(self.store, rid, "not-now", now=NOW + timedelta(minutes=3), out=self.out.append)

    def test_a_no_wins_over_a_yes_that_has_not_started(self):
        sha, rec = self.approved()
        self.assertEqual(self.no(rec["id"]), 0, self.out)
        self.assertEqual(self.deploy(rec["id"]), 0, "the owner said no: nothing failed")
        self.assertIn("is declined; nothing was run", self.out[-1])
        self.assertEqual((self.store.read(rec["id"])["state"], self.marker.exists(), self.alert.exists()), ("declined", False, False))
        self.assertEqual([e["action"] for _, _, e in log.entries(self.store)], ["deploy", "decline"])

    def test_a_no_at_the_very_last_moment_wins_too(self):
        sha, rec = self.approved()
        real = deploy.approved_in_log
        with mock.patch.object(deploy, "approved_in_log", lambda s, r: self.no(r["id"]) == 0 and real(s, r)):
            self.assertEqual(self.deploy(rec["id"]), 0)
        self.assertEqual((self.store.read(rec["id"])["state"], self.marker.exists()), ("declined", False))

    def test_a_kill_in_the_middle_of_a_no_never_installs(self):
        """Killed at each write of the no, whichever comes first: a signed no and an installed commit never go together, and
        a no without its signed line is named by verify-log."""
        for n, step in enumerate(("before", "between")):
            sha, rec = self.approved("4.9.%d" % n)
            write, add, done = queue.Store.write, log.add, []

            def killing(real):
                def f(*args, **kw):
                    if len(done) == n:
                        raise SystemExit("killed")
                    done.append(real)
                    return real(*args, **kw)
                return f
            with mock.patch.object(queue.Store, "write", killing(write)), mock.patch.object(log, "add", killing(add)), \
                    self.assertRaises(SystemExit):
                self.no(rec["id"])
            signed = [e["action"] for _, _, e in log.entries(self.store) if e["id"] == rec["id"]]
            self.assertEqual(self.deploy(rec["id"]), 0, self.out)
            installed = self.marker.exists() and self.marker.read_text().split()[0] == sha
            self.assertEqual((signed, installed), (["deploy"], step == "before"), step)
            missing = [(p.name, why) for p, _, _, why in verify.unsigned(self.store)]
            self.assertEqual(missing, [] if step == "before" else [(rec["id"] + ".json", "declined, but its signed line is not in the log")])

    def test_a_no_that_cannot_be_logged_still_holds_and_says_so(self):
        sha, rec = self.approved()
        with mock.patch.object(log, "add", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(self.no(rec["id"]), 1)
        self.assertIn("is declined, but the signed line could not be written", self.out[-1])
        self.assertEqual((self.deploy(rec["id"]), self.marker.exists()), (0, False))

    def test_a_no_comes_too_late_once_it_deploys(self):
        sha, rec = self.approved()
        real, said = deploy.run_script, []
        with mock.patch.object(deploy, "run_script", lambda *a: said.append(self.no(rec["id"])) or real(*a)):
            self.assertEqual(self.deploy(rec["id"]), 0, self.out)
        self.assertEqual((said, self.store.read(rec["id"])["state"]), ([1], "deployed"))

    # a run that was cut off
    def test_a_run_holds_its_own_lock_while_it_waits_for_its_turn(self):
        sha, rec = self.approved()
        own = self.store.run_lock(rec["id"])
        with queue.Lock(self.data / "lock"):
            t = threading.Thread(target=lambda: self.deploy(rec["id"]), daemon=True)
            t.start()
            end = time.monotonic() + 20
            while not queue.lock_held(own) and time.monotonic() < end:
                time.sleep(0.05)
            self.assertEqual([r["id"] for r in self.store.runs(NOW + timedelta(days=1))[0]], [rec["id"]])
        t.join(120)
        self.assertEqual(self.store.read(rec["id"])["state"], "deployed")
        self.assertFalse(queue.lock_held(own))

    def test_a_new_run_closes_the_ones_that_were_cut_off(self):
        """The lock is one for all repositories: whoever holds it knows that no other deploying record is alive."""
        sha, rec = self.approved()
        cut = self.store.write(dict(rec, id="20261020-090000-other-" + sha[:7], repo="you/other", state="deploying"))
        waits = self.store.write(dict(rec, id="20261020-090001-other-" + sha[:7], repo="you/other"))
        seen = []
        real = deploy.run_script
        with mock.patch.object(deploy, "run_script", lambda *a: seen.append(self.store.read(cut["id"])) or real(*a)):
            self.assertEqual(self.deploy(rec["id"]), 0, self.out)
        self.assertEqual((seen[0]["state"], seen[0]["reason"]), ("failed", "the deploy was cut off before it ended"))
        self.assertTrue((self.store.done / (cut["id"] + ".json")).is_file())
        self.assertEqual(self.store.read(waits["id"])["state"], "approved", "that one may be next in line")

    # zeus rollback by hand
    def test_rollback_by_hand_goes_one_step_back(self):
        first, second = self.live("4.9.0", "4.9.1")
        self.assertEqual(self.roll(), 0, self.out)
        rec = self.rollback_record()
        self.assertEqual((rec["action"], rec["state"], rec["sha"], rec["version"]), ("rollback", "approved", first, "4.9.0"))
        self.assertEqual(rec["from"], {"sha": second, "version": "4.9.1"})
        self.assertEqual(self.janus_requests()[-1]["action"], "rollback")
        self.assertIsNone(self.janus_requests()[-1]["user"])
        self.assertEqual(self.janus_requests()[-1]["via"], "ssh", "without via Janus takes it for the page and refuses")
        entry = [e for _, _, e in log.entries(self.store) if e["action"] == "rollback"][0]
        self.assertTrue(log.check(entry))
        self.assertEqual(entry["by"]["user"], OWNER)
        self.assertEqual(self.runs()[-1][1], "--unit=zeus-deploy-" + rec["id"])
        self.assertEqual(self.deploy(rec["id"]), 0, self.out)
        self.assertEqual(self.store.read(rec["id"])["state"], "deployed")
        st = self.state()
        self.assertEqual(st["deployed"]["sha"], first)
        self.assertIsNone(st["previous"])
        self.assertEqual(self.marker.read_text().split()[0], first)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.clone), first)
        self.assertIn("rolled back to you/app 4.9.0", self.out[-1])

    def test_a_rollback_that_ended_at_once_keeps_its_end(self):
        self.live("4.9.0", "4.9.1")

        def start(rid):
            self.store.write(dict(self.store.read(rid), state="failed", reason="the build failed"))
            return True, "zeus-deploy-x"
        with mock.patch.object(approve, "start_deploy", start):
            self.roll()
        self.assertEqual(self.rollback_record()["state"], "failed")

    def test_two_rollbacks_in_one_second_are_two_records(self):
        self.live("4.9.0", "4.9.1")
        real, codes = approve.Janus.run, []

        def run(janus):                                        # the second one comes in while Janus looks at the first
            with mock.patch.object(approve.Janus, "run", real):
                codes.append(self.roll())
            return real(janus)
        with mock.patch.object(approve.Janus, "run", run):
            codes.append(self.roll())
        self.assertEqual(codes, [0, 0], self.out)
        ids = sorted(r["id"] for r in self.store.pending(("approved",)))
        self.assertEqual(len(ids), 2)
        self.assertEqual(sorted(e["id"] for _, _, e in log.entries(self.store) if e["action"] == "rollback"), ids)
        self.assertEqual([self.deploy(ids[0]), self.deploy(ids[1])], [0, 1])
        self.assertEqual([self.store.read(i)["state"] for i in ids], ["deployed", "failed"])
        self.assertEqual(self.state()["deployed"]["version"], "4.9.0")

    def test_a_rollback_is_written_in_one_step_under_the_lock_and_before_its_line(self):
        self.live("4.9.0", "4.9.1")
        held, order, lock = [], [], self.data / "queue.lock"
        write, add = queue.Store.write, log.add
        with mock.patch.object(queue.Store, "write", lambda s, r: (held.append(queue.lock_held(lock)), order.append("record"), write(s, r))[2]), \
             mock.patch.object(log, "add", lambda *a, **k: (held.append(queue.lock_held(lock)), order.append("line"), add(*a, **k))[2]):
            self.assertEqual(self.roll(), 0, self.out)
        self.assertEqual((set(held), order[:2]), ({True}, ["record", "line"]))
        with mock.patch.dict(os.environ, {"ZEUS_FAKE_JANUS": "failed"}):
            self.roll(now=NOW + timedelta(hours=2))
        self.assertEqual(len([r for r in self.store.history() if r.get("action") == "rollback" and r["state"] == "failed"]), 1)

    # the line Zeus prints (issue #27's twin): who approved it, as the signed line has it
    def test_the_rollback_line_names_who_approved_it(self):
        self.live("4.9.0", "4.9.1")
        self.assertEqual(self.roll(), 0, self.out)
        rid = self.rollback_record()["id"]
        self.assertEqual(self.out[-1], "%s: rollback of you/app 4.9.1 → 4.9.0 approved by %s; running as zeus-deploy-%s"
                         % (rid, OWNER, rid))

    def test_a_rollback_without_a_login_names_the_device(self):
        self.live("4.9.0", "4.9.1")
        with mock.patch.dict(os.environ, {"ZEUS_FAKE_JANUS_NODES": json.dumps({PHONE_IP: ["phone", None]})}):
            self.assertEqual(self.roll(), 0, self.out)
        rid = self.rollback_record()["id"]
        self.assertEqual(self.out[-1], "%s: rollback of you/app 4.9.1 → 4.9.0 approved from phone (Janus named no "
                                       "login); running as zeus-deploy-%s" % (rid, rid))
        entry = [e for _, _, e in log.entries(self.store) if e["action"] == "rollback"][0]
        self.assertIsNone(entry["by"]["user"])

    def test_rolling_back_twice_goes_one_step_further(self):
        a, b, c = self.live("4.9.0", "4.9.1", "4.9.2")
        self.assertEqual(self.roll(), 0, self.out)
        self.assertEqual(self.deploy(self.rollback_record()["id"]), 0, self.out)
        self.assertEqual((self.state()["deployed"]["sha"], self.state()["previous"]["sha"]), (b, a))
        self.assertEqual(self.roll(now=NOW + timedelta(hours=2)), 0, self.out)
        rid = [r for r in self.store.pending(("approved",)) if r.get("action") == "rollback"][0]["id"]
        self.assertEqual(self.deploy(rid), 0, self.out)
        self.assertEqual(self.state()["deployed"]["sha"], a)
        self.assertEqual(self.marker.read_text().split()[0], a)

    def test_rollback_is_refused_when_there_is_no_previous(self):
        self.live("4.9.0")
        self.assertEqual(self.roll(), 1)
        self.assertEqual(self.out, ["zeus rollback: you/app has no previous approved commit to go back to; nothing was done."])
        self.assertEqual(self.janus_requests()[-1]["action"], "deploy", "Janus was not asked")

    def test_rollback_cancelled_wrong_target_and_janus_refused(self):
        first, second = self.live("4.9.0", "4.9.1")
        n = len(self.janus_requests())
        self.assertEqual(self.roll(answer="no\n"), 1)
        self.assertEqual(self.out, ["zeus rollback: cancelled; nothing was done."])
        self.assertEqual(len(self.janus_requests()), n)
        throne = approve.caller(OWNER, PHONE_IP, env={})
        self.assertEqual(self.roll(who=throne, sha=second), 1)
        self.assertIn("is not the one the page showed", self.out[0])
        self.assertEqual(self.roll(who=throne), 1)
        self.assertIn("--sha is required from the Throne", self.out[0])
        other = approve.caller(None, None, env={"SSH_CONNECTION": "203.0.113.99 1 2 3"})
        self.assertEqual(self.roll(who=other), 1)
        self.assertIn("Janus refused", self.out[0])
        self.assertEqual(self.state()["deployed"]["sha"], second)

    def test_a_stale_rollback_is_refused_by_deploy_run(self):
        first, second = self.live("4.9.0", "4.9.1")
        self.assertEqual(self.roll(), 0, self.out)
        rid = self.rollback_record()["id"]
        self.live("4.9.2")                                    # something else lands before the rollback runs
        self.assertEqual(self.deploy(rid), 1)
        self.assertIn("is no longer %s" % first[:7], self.store.read(rid)["reason"])
        self.assertEqual(self.state()["deployed"]["version"], "4.9.2")

    def test_a_failed_hand_rollback_restores_what_ran(self):
        first, second = self.live("4.9.0", "4.9.1")
        self.roll()
        rid = self.rollback_record()["id"]
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY": "fail-install", "FAKE_DEPLOY_ONLY": "4.9.0"}):
            self.assertEqual(self.deploy(rid), 1)
        self.assertEqual(self.store.read(rid)["state"], "rolled-back")
        self.assertEqual(self.marker.read_text().split()[0], second, "4.9.1, which ran before the rollback, runs again")


if __name__ == "__main__":
    import unittest
    unittest.main()
