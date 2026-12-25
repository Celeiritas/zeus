"""zeus-root keys, revoke, rebind, pause, resume and verify-log (root/zeus_root/commands.py, design §16.10)."""
from dataclasses import replace
import json
import os
from unittest import mock

from tests import root_support
from tests.root_support import Phone, whois
from tests.test_root_enroll import Desk
from tests.test_root_runner import FAIL_AFTER, RunnerCase
from zeus_root import canon, cli, commands, config, state
from zeus_root.ctx import CmdResult

NEW_IP = "192.0.2.50"


class CommandCase(RunnerCase):
    def setUp(self):
        super().setUp()
        self.phone = Phone(self.ctx)
        self.pc = Phone(self.ctx, action="self-test", node_id="nPC2CNTRL")

    def cli(self, *argv, answers=()):
        """(exit code, everything it said)."""
        self.desk = Desk(answers)
        self.ctx.ask, self.ctx.tell = self.desk.ask, self.desk.say
        with mock.patch("builtins.print", lambda text="", **kw: self.desk.say(str(text))):
            code = cli.main(list(argv), self.ctx)
        return code, self.desk.text

    def key(self, phone):
        return config.load_keys(self.ctx)[phone.key.ref]

    def at_new_address(self, *args, **kw):
        self.ctx.cmd.answers[("/usr/bin/tailscale", "whois", "--json", NEW_IP)] = CmdResult(0, whois(*args, **kw), "")


class KeysTest(CommandCase):
    def test_keys_shows_no_ids(self):
        code, text = self.cli("keys")
        self.assertEqual(code, 0)
        for phone in (self.phone, self.pc):
            self.assertIn(phone.key.ref, text)
            self.assertNotIn(canon.b64u_encode(phone.key.id), text)
            self.assertNotIn(canon.b64u_encode(phone.key.user), text)

    def test_none(self):
        config.save_keys(self.ctx, {})
        self.assertIn("No key is registered", self.cli("keys")[1])

    def test_usage(self):
        for argv in (["revoke"], ["revoke", "a", "b"], ["rebind", "a"], ["keys", "x"], ["pause", "x"], ["nothing"], []):
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv)[0], 2)

    def test_a_key_registered_while_the_owner_reads(self):
        """It is shown and asked about too, never left working without a word."""
        late = replace(self.phone.key, id=b"late" * 8, ref=canon.key_ref(b"late" * 8))

        def slow_yes():
            known = config.load_keys(self.ctx)
            known[late.ref] = late
            config.save_keys(self.ctx, known)
            return "yes"
        code, text = self.cli("revoke", "phone", answers=[slow_yes, "yes"])
        self.assertEqual(code, 0)
        self.assertIn("changed meanwhile", text)
        self.assertEqual([k.ref for k in config.load_keys(self.ctx).values() if k.revoked is None and k.node_name == "phone"], [])

    def test_a_keys_file_that_does_not_read_back(self):
        (self.ctx.etc / "keys.json").write_text("{")
        for argv in (["keys"], ["revoke", "x"], ["verify-log"]):
            code, text = self.cli(*argv, answers=["yes"])
            self.assertEqual(code, 1)
            self.assertIn("does not read back", text)


class RevokeTest(CommandCase):
    def test_review_reprompt_keeps_original_device_ids(self):
        """Two devices share a name. One loses its last live key under that name during confirmation."""
        self.assertEqual(self.phone.key.node_name, self.pc.key.node_name)
        self.assertNotEqual(self.phone.key.node_id, self.pc.key.node_id)
        late = Phone(self.ctx, action="restart-resolved", node_id=self.phone.key.node_id, register=False)

        def changed():
            known = config.load_keys(self.ctx)
            known[late.key.ref] = replace(late.key, node_name="renamed")
            known[self.phone.key.ref] = replace(self.phone.key, revoked="2026-11-06T21:20:00+00:00")
            config.save_keys(self.ctx, known)
            return "yes"

        code, text = self.cli("revoke", "phone", answers=[changed, "yes", "yes"])
        self.assertEqual(code, 0, text)
        self.assertIsNotNone(self.key(late).revoked, text)
        self.assertIn(late.key.ref, text)
        self.assertIsNotNone(self.key(self.pc).revoked)

    def test_review_rebind_during_revoke_asks_about_current_siblings(self):
        other = Phone(self.ctx, action="restart-resolved", node_id="nOTHER9")
        self.at_new_address(other.key.node_id, other.key.node_name)

        def moved():
            # The other terminal performs a real rebind while revoke waits for its answer.
            with mock.patch.object(self.ctx, "ask", return_value="yes"):
                commands.rebind(self.ctx, [self.phone.key.ref, NEW_IP], lambda line: None)
            return "yes"

        code, text = self.cli("revoke", self.phone.key.ref, answers=[moved, "yes", "yes"])
        self.assertEqual(code, 0, text)
        self.assertIsNotNone(self.key(other).revoked, text)
        self.assertIn(other.key.ref, text)
        self.assertIsNotNone(self.key(self.phone).revoked)

    def test_by_ref_and_by_device(self):
        code, text = self.cli("revoke", self.phone.key.ref, answers=["yes"])
        self.assertEqual(code, 0, text)
        self.assertIsNotNone(self.key(self.phone).revoked)
        self.assertIsNone(self.key(self.pc).revoked)
        self.assertEqual(self.cli("revoke", "nPC2CNTRL", answers=["yes"])[0], 0)
        self.assertIsNotNone(self.key(self.pc).revoked)
        labels = json.loads((self.ctx.etc / "labels.json").read_text())["labels"]
        self.assertTrue(all(row["revoked"] for row in labels))
        self.assertEqual(self.cli("revoke", "nPC2CNTRL", answers=["yes"])[0], 1)          # nothing left to end

    def test_the_rest_of_a_lost_phone(self):
        """One key by its ref: the owner is asked about the others, and told what still works. A device by its name takes
        its keys from under an older name along."""
        other = Phone(self.ctx, action="restart-resolved")
        known = config.load_keys(self.ctx)
        known[other.key.ref] = root_support.make_key(**dict(other.key.__dict__, node_name="old-name"))
        config.save_keys(self.ctx, known)
        code, text = self.cli("revoke", self.phone.key.ref, answers=["yes", "no"])
        self.assertIn("STILL WORKING on that device: " + other.key.ref, text)
        self.assertIsNone(self.key(other).revoked)
        self.cli("revoke", other.key.ref, answers=["yes"])
        self.setUp()
        other = Phone(self.ctx, action="restart-resolved")
        self.assertEqual(self.cli("revoke", self.phone.key.ref, answers=["yes", "yes"])[0], 0)
        self.assertIsNotNone(self.key(other).revoked)
        self.setUp()
        other = Phone(self.ctx, action="restart-resolved")
        known = config.load_keys(self.ctx)
        known[other.key.ref] = root_support.make_key(**dict(other.key.__dict__, node_name="old-name"))
        config.save_keys(self.ctx, known)
        code, text = self.cli("revoke", "phone", answers=["yes"])
        self.assertIsNotNone(self.key(other).revoked)
        self.assertNotIn("STILL WORKING", text)

    def test_the_label_file_cannot_stop_a_revoke(self):
        with mock.patch.object(config, "save_labels", side_effect=OSError(28, "full")):
            code, text = self.cli("revoke", "phone", answers=["yes"])
        self.assertEqual(code, 0)
        self.assertIn("still shows the old one", text)
        self.assertIsNotNone(self.key(self.phone).revoked)

    def test_a_revoked_key_starts_nothing(self):
        rec = self.phone.record()
        self.cli("revoke", "phone", answers=["yes"])
        self.put(rec)
        self.start()
        self.assertEqual((self.line(rec)["reason"], self.ran()), ("revoked-key", []))

    def test_only_a_yes(self):
        for answers in (["no"], [""], []):
            self.assertEqual(self.cli("revoke", "phone", answers=answers)[0], 1)
            self.assertIsNone(self.key(self.phone).revoked)

    def test_it_works_while_other_files_are_broken(self):
        (self.ctx.etc / "actions.json").write_text("{")
        os.chmod(self.ctx.etc / "config.json", 0o666)
        self.assertEqual(self.cli("revoke", "phone", answers=["yes"])[0], 0)
        self.assertIsNotNone(self.key(self.phone).revoked)

    def test_a_key_registered_while_the_owner_reads_is_kept(self):
        real = Desk.ask

        def ask(desk, prompt):
            self.late = Phone(self.ctx, node_id="nTHIRD")
            return real(desk, prompt)
        with mock.patch.object(Desk, "ask", ask):
            self.cli("revoke", self.phone.key.ref, answers=["yes"])
        self.assertIsNone(self.key(self.late).revoked)

    def test_busy(self):
        with self.lock_held():
            code, text = self.cli("revoke", "phone", answers=["yes"])
        self.assertEqual(code, 1)
        self.assertIn("try again in a moment", text)


class RebindTest(CommandCase):
    def test_the_keys_follow_the_phone(self):
        self.at_new_address("nNEW9CNTRL", "phone-1")
        code, text = self.cli("rebind", "nTEST1CNTRL", NEW_IP, answers=["yes"])
        self.assertEqual(code, 0, text)
        for word in ("nTEST1CNTRL", "nNEW9CNTRL", "phone-1", "owner@example.com", self.phone.key.ref):
            self.assertIn(word, text)
        k = self.key(self.phone)
        self.assertEqual((k.node_id, k.node_name, k.user, k.spki), ("nNEW9CNTRL", "phone-1", self.phone.key.user,
                                                                  self.phone.key.spki))
        self.assertEqual(self.key(self.pc).node_id, "nPC2CNTRL")
        old, new = self.phone.record(), self.phone.record(seen={"node_id": "nNEW9CNTRL"}, exp=int(self.ctx.now()) + 150)
        self.put(old)
        self.put(new)
        self.start()
        self.assertEqual((self.line(old)["reason"], self.line(new)["outcome"]), ("wrong-device", "done"))

    def test_refusals(self):
        cases = {"another login": lambda: self.at_new_address("n2", "x", "guest@example.com"),
                 "a tagged device": lambda: self.at_new_address("n2", "x", Tags=["tag:x"]),
                 "nobody": lambda: self.ctx.cmd.answers.update(
                     {("/usr/bin/tailscale", "whois", "--json", NEW_IP): CmdResult(1, "", "no")}),
                 "the same device": lambda: self.at_new_address()}
        for what, make in cases.items():
            with self.subTest(what):
                make()
                self.assertEqual(self.cli("rebind", "nTEST1CNTRL", NEW_IP, answers=["yes"])[0], 1)
                self.assertEqual(self.key(self.phone).node_id, "nTEST1CNTRL")
        self.at_new_address("nNEW9CNTRL")
        self.assertEqual(self.cli("rebind", "nTEST1CNTRL", NEW_IP, answers=["no"])[0], 1)
        self.assertEqual(self.cli("rebind", "nTEST1CNTRL", "--help", answers=["yes"])[0], 1)
        self.assertEqual(self.cli("rebind", "nobody", NEW_IP, answers=["yes"])[0], 1)
        Phone(self.ctx, node_id="nTHIRD")                       # both devices are called "phone"
        self.assertIn("more than one device", self.cli("rebind", "phone", NEW_IP, answers=["yes"])[1])
        self.assertEqual(self.key(self.phone).node_id, "nTEST1CNTRL")


class PauseTest(CommandCase):
    def test_pause_and_resume(self):
        self.assertEqual(self.cli("pause")[0], 0)
        self.at(999999)
        rec = self.phone.record()
        self.put(rec)
        self.start()
        self.assertEqual(self.line(rec)["reason"], "paused")
        self.assertEqual(self.cli("resume")[0], 0)
        rec = self.phone.record(exp=int(self.ctx.now()) + 150)
        self.put(rec)
        self.start()
        self.assertEqual(self.line(rec)["outcome"], "done")
        self.assertIn("no pause", self.cli("resume")[1])

    def test_resume_ends_root_s_own_pause(self):
        state.set_pause(self.ctx, self.ctx.now() + 3600, "3 counted refusals")
        self.cli("resume")
        self.assertIsNone(state.pause_until(self.ctx))


class VerifyLogTest(CommandCase):
    def log(self):
        (path,) = [p for p in self.ctx.log.iterdir() if p.name.startswith("runs-")]
        return path

    def fill(self):
        """Lines of many kinds: done, failed, refused before and after the signature, garbage, a check of a key."""
        self.scripts(restart_resolved=FAIL_AFTER)
        other = Phone(self.ctx, action="restart-resolved")
        records = [self.phone.record(), other.record(), self.phone.record(bad_sig=True),
                   self.phone.record(exp=int(self.ctx.now()) - 5), self.phone.record(action=canon.CHECK_KEY,
                                                                                   exp=int(self.ctx.now()) + 160), b"{"]
        for r in records:
            self.put(r)
            self.start()

    def test_a_good_log(self):
        self.fill()
        code, text = self.cli("verify-log")
        self.assertEqual(code, 0, text)
        self.assertIn("6 lines, 4 good signatures, no problem found", text)
        self.cli("revoke", "phone", answers=["yes"])                       # a revoked key still counts
        self.assertEqual(self.cli("verify-log")[0], 0)

    def test_every_kind_of_change_shows(self):
        self.fill()
        good = self.log().read_bytes()
        lines = good.splitlines(keepends=True)

        def edit(n, f):
            obj = json.loads(lines[n])
            f(obj)
            return b"".join(lines[:n] + [canon.canonical(obj) + b"\n"] + lines[n + 1:])
        last = len(lines) - 2                                              # the check of a key: signed
        cases = {"a line gone": b"".join(lines[:1] + lines[2:]), "a line changed": edit(0, lambda o: o.update(t="x")),
                 "not JSON": good.replace(b"{", b"[", 1)}
        for what, data in cases.items():
            with self.subTest(what):
                self.log().write_bytes(data)
                self.assertEqual(self.cli("verify-log")[0], 1)
        forged = {"does not carry a good signature": lambda o: o["assertion"].update(signature="AAAA"),
                  "another challenge": lambda o: o.update(challenge="00" * 32),
                  "no whole signature": lambda o: o.pop("assertion"),
                  "keys.json does not hold": lambda o: o["key"].update(ref="0" * 16),
                  "another action": lambda o: o.update(action="close-media-lan")}
        for why, change in forged.items():
            with self.subTest(why):
                self.log().write_bytes(edit(last, change))
                code, text = self.cli("verify-log")
                self.assertEqual(code, 1)
                self.assertIn(why, text)

    def rewrite(self, change):
        """Forge the log the way somebody who can write it would: change the objects, then make the chain right again."""
        import hashlib
        objs, prev, out = [json.loads(x) for x in self.good.splitlines()], None, b""
        for o in change(objs) or objs:
            raw = canon.canonical(dict(o, prev=prev))
            prev, out = hashlib.sha256(raw).hexdigest(), out + raw + b"\n"
        self.log().write_bytes(out)
        return self.cli("verify-log")

    def test_forgeries_with_a_good_chain(self):
        self.fill()
        self.good = self.log().read_bytes()
        self.assertEqual(self.rewrite(lambda o: None)[0], 0)
        done, check = 0, next(i for i, x in enumerate(self.good.splitlines()) if b"key-checked" in x)
        cases = {
            "a check of a key passed off as a run": lambda o: o[check].update(outcome="done", action="restart-bluetooth"),
            "the same with its params": lambda o: o[check].update(outcome="done", action="restart-bluetooth", params={}),
            "a line twice": lambda o: o + [o[done]],
            "a run without a signature, as if an undo": lambda o: o + [{"run": "u" + "1" * 20, "of": "r" + "1" * 20,
                                                                      "outcome": "done", "action": "restart-bluetooth"}],
            "an undo of another run": lambda o: o + [{"run": "u" + "1" * 20, "of": "r" + "2" * 20, "outcome": "undone"}],
            "an unknown outcome": lambda o: o + [{"run": "r" + "1" * 20, "outcome": "fine"}],
            "without its challenge": lambda o: o[done].pop("challenge"),
            "another run id": lambda o: o[done].update(run="r" + "3" * 20),
            "another expiry": lambda o: o[done].update(exp=1),
            "another list": lambda o: o[done].update(list="0" * 64)}
        for what, change in cases.items():
            with self.subTest(what):
                code, text = self.rewrite(lambda o: x if isinstance(x := change(o), list) else None)
                self.assertEqual(code, 1, text)

    def test_refusals_after_a_good_signature_are_checked(self):
        """Every reason that says the signature was good, a busy one included."""
        self.fill()
        good = json.loads(self.log().read_bytes().splitlines()[0])
        with self.lock_held():
            self.put(self.phone.record(exp=int(self.ctx.now()) + 170))
            self.start()
        self.assertEqual(self.cli("verify-log")[0], 0)
        self.good = self.log().read_bytes()
        for over in [{"reason": r} for r in commands.SIGNED_REASONS] + [{"reason": "busy", "signed": True}]:
            line = dict({"run": "r" + "4" * 20, "outcome": "refused", "action": "restart-bluetooth", "key": good["key"],
                         "assertion": dict(good["assertion"], signature="AAAA")}, **over)
            with self.subTest(over=over):
                self.assertEqual(self.rewrite(lambda o: o + [line])[0], 1)

    def test_a_waiting_run_does_not_tell_its_nonce(self):
        """The nonce is what a check-in needs, so no readable file holds it before the wait is over."""
        close = Phone(self.ctx, action="close-media-lan")
        rec = close.record()
        self.put(rec)
        self.start()
        self.put(rec)                                  # sent again meanwhile: refused, and still not told
        self.start()
        files = [p for d in (self.ctx.log, self.ctx.run / "results") for p in d.iterdir()]
        self.assertTrue(files)
        for p in files:
            self.assertNotIn(rec["nonce"], p.read_text())

    def test_an_empty_log(self):
        code, text = self.cli("verify-log")
        self.assertEqual(code, 0)
        self.assertIn("A log that was deleted looks the same", text)

    def test_put_backs_and_undos(self):
        """The undo's own line has no signature and needs none; the run's line keeps its own."""
        close = Phone(self.ctx, action="close-media-lan")
        self.put(close.record())
        self.start()
        self.at(700)
        self.start()
        code, text = self.cli("verify-log")
        self.assertEqual(code, 0, text)
        self.assertIn("2 lines, 1 good signatures", text)


if __name__ == "__main__":
    import unittest
    unittest.main()
