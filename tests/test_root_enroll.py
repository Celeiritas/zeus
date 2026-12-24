"""zeus-root enroll (root/zeus_root/enroll.py, words.py): the sitting of design §16.11, through the real gate, with a
software phone. Linux only."""
import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import root_support
from tests.root_support import (FIXTURES, GateServer, PC_IP, PHONE_IP, good_tree, install_config, install_list, need,
                                serve_ok, tailnet, whois)
from zeus_root import canon, cli, config, enroll, logs, state, webauthn, words
from zeus_root.ctx import NoTerminal

FLAGS = 0x01 | 0x04 | 0x08 | 0x10 | 0x40            # UP, UV, BE, BS, AT


class NewPhone:
    """Makes passkeys the way Android does for the key page: a P-256 key each, its COSE form in the authenticator data."""

    def __init__(self, cfg):
        self.cfg, self.privs = cfg, {}

    def key(self, action, sitting, flags=FLAGS, origin=None, rp=None, typ="webauthn.create", extra=None, tail=b"",
            other_spki=False, cid=None):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        def new():
            priv = ec.generate_private_key(ec.SECP256R1())
            return priv, priv.public_key().public_bytes(serialization.Encoding.DER,
                                                        serialization.PublicFormat.SubjectPublicKeyInfo)
        priv, spki = new()
        cid = os.urandom(16) if cid is None else cid
        self.privs[action] = priv
        client = dict({"type": typ, "challenge": sitting, "origin": origin or self.cfg["origin"], "crossOrigin": False},
                      **(extra or {}))
        auth = (hashlib.sha256((rp or self.cfg["rp_id"]).encode()).digest() + bytes([flags]) + bytes(4) + bytes(16)
                + len(cid).to_bytes(2, "big") + cid + enroll.cose(-7, spki) + tail)
        return {"action": action, "credentialId": canon.b64u_encode(cid),
                "publicKey": canon.b64u_encode(new()[1] if other_spki else spki), "alg": -7,
                "clientDataJSON": canon.b64u_encode(json.dumps(client).encode()),
                "authenticatorData": canon.b64u_encode(auth)}


class Desk:
    """The owner at the terminal: answers the prompts from a list, keeps what was asked and said."""

    def __init__(self, answers):
        self.answers, self.asked, self.said = list(answers), [], []

    def ask(self, prompt):
        self.asked.append(prompt)
        if not self.answers:
            raise NoTerminal("no terminal")
        return self.answers.pop(0)

    def say(self, text):
        self.said.append(text)

    @property
    def text(self):
        return "\n".join(self.said)

    def code(self):
        line = next(x for x in self.text.splitlines() if x.strip().replace(" ", "").isdigit())
        return line.replace(" ", "")


class EnrollCase(unittest.TestCase):
    def setUp(self):
        need("linux", "cryptography")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = root_support.make_ctx(tmp.name, lock_wait_s=0.2)
        install_list(self.ctx)
        self.cfg = install_config(self.ctx)
        good_tree(self.ctx)
        serve_ok(self.ctx, self.cfg)
        tailnet(self.ctx, {PHONE_IP: whois(), PC_IP: whois("nPC2CNTRL", "pc"),
                           "192.0.2.30": whois("nGUEST3CNTRL", "guest", "guest@example.com")})
        folder = Path(tmp.name) / "gate"
        folder.mkdir()
        self.gate = GateServer(self.ctx, folder)
        self.addCleanup(self.gate.close)
        self.phone = NewPhone(self.cfg)
        self.actions = sorted(config.load_actions(self.ctx)[0])

    def sitting(self, *steps, answers=("", "yes", "yes"), wanted=()):
        """Run enroll; each step is called once, in turn, while root waits for the phone. Returns the exit or NoSitting."""
        self.desk, steps = Desk(answers), list(steps)
        self.ctx.ask = self.desk.ask

        def sleep(seconds):
            self.ctx.now.t += seconds
            if steps:
                steps.pop(0)()
            else:
                self.ctx.now.t += 60
        with mock.patch.object(enroll.time, "sleep", sleep):
            try:
                return enroll.enroll(self.ctx, list(wanted), self.desk.say)
            except enroll.NoSitting as e:
                return str(e)

    def submit(self, ip=PHONE_IP, login="owner@example.com", change=None, code=None, label="My phone", want=200, **key):
        def step():
            headers = {"X_Forwarded_For": ip, "Tailscale_User_Login": login}
            status, window = self.gate.call("enrol", **headers)
            self.assertEqual(status, 200, window)
            body = {"sitting": window["sitting"], "code": code or self.desk.code(), "label": label,
                    "keys": [self.phone.key(a["action"], window["sitting"], **key) for a in window["actions"]]}
            if change:
                change(body)
            self.body = body
            status, answer = self.gate.call("enrol", body, **headers)
            self.assertEqual(status, want, answer)
        return step

    def nothing_written(self):
        self.assertEqual((config.load_keys(self.ctx), config.load_owners(self.ctx)), ({}, []))
        self.assertFalse((self.ctx.etc / "labels.json").exists())
        self.cleaned_up()

    def cleaned_up(self):
        self.assertFalse((self.ctx.run / "enrol-window.json").exists())
        self.assertEqual(list((self.ctx.run / "enrol").iterdir()), [])
        self.assertEqual(list((self.ctx.run / "work").iterdir()), [])


class SittingTest(EnrollCase):
    def test_the_whole_first_sitting(self):
        self.assertEqual(self.sitting(self.submit()), 0, None)
        keys = config.load_keys(self.ctx)
        self.assertEqual(sorted(k.action for k in keys.values()), self.actions)
        for k in keys.values():
            self.assertEqual((k.node_id, k.node_name, k.login, k.label, k.be, k.claim, k.revoked),
                             ("nTEST1CNTRL", "phone", "owner@example.com", "My phone", True, "synced", None))
            self.assertEqual(k.words, " ".join(words.check_words(self.body["sitting"], self.body["keys"])))
        self.assertEqual(len({k.user for k in keys.values()}), len(self.actions))
        self.assertEqual(config.load_owners(self.ctx), ["owner@example.com"])
        for name, mode in (("keys.json", 0o640), ("owners.json", 0o640), ("labels.json", 0o644)):
            self.assertEqual(stat.S_IMODE(os.stat(self.ctx.etc / name).st_mode), mode)
        labels = (self.ctx.etc / "labels.json").read_text()
        for k in keys.values():
            self.assertNotIn(canon.b64u_encode(k.id), labels + self.desk.text)
            self.assertNotIn(canon.b64u_encode(k.user), labels + self.desk.text)
        self.cleaned_up()
        self.assertEqual(config.file_problems(self.ctx), [])

    def test_the_new_keys_work(self):
        """The gate offers them, the phone signs, root runs: registration and use fit together."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from zeus_root import runner
        self.assertEqual(self.sitting(self.submit()), 0)
        status, began = self.gate.call("begin", {"action": "restart-bluetooth"})
        self.assertEqual(status, 200, began)
        key = next(k for k in config.load_keys(self.ctx).values() if k.action == "restart-bluetooth")
        client = json.dumps({"type": "webauthn.get", "challenge": began["challenge"], "origin": began["origin"]}).encode()
        auth = hashlib.sha256(began["rpId"].encode()).digest() + bytes([0x1D]) + bytes(4)
        sig = self.phone.privs["restart-bluetooth"].sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        b = canon.b64u_encode
        status, done = self.gate.call("finish", {
            "nonce": began["nonce"], "credentialId": began["allowCredentials"][0]["id"], "clientDataJSON": b(client),
            "authenticatorData": b(auth), "signature": b(sig), "userHandle": b(key.user)})
        self.assertEqual(status, 200, done)
        runner.start(self.ctx)
        self.assertEqual(logs.read_result(self.ctx, done["run"])["state"], "done")

    def test_what_the_owner_reads_before_each_yes(self):
        self.sitting(self.submit())
        self.assertEqual(len(self.desk.asked), 3)
        self.assertIn(self.cfg["origin"], self.desk.text)
        for text in ("phone", "owner@example.com", "My phone", "%d keys" % len(self.actions), "cannot check it",
                     "in the phone's password manager"):
            self.assertIn(text, self.desk.text)
        self.assertIn("these %d keys" % len(self.actions), self.desk.asked[1])
        self.assertIn("exactly these words", self.desk.asked[2])
        self.assertIn("  ".join(words.check_words(self.body["sitting"], self.body["keys"])), self.desk.text)

    def test_only_a_typed_yes_counts(self):
        for answers in (("", "no"), ("", ""), ("", "y"), ("", "yes", "no"), ("", "yes", ""), ("", "yes", "yes please")):
            with self.subTest(answers=answers):
                self.setUp()
                self.assertIn("did not say yes", self.sitting(self.submit(), answers=answers))
                self.nothing_written()

    def test_no_terminal(self):
        """A pipe, a timer or a session without a terminal cannot even open the window."""
        with self.assertRaises(NoTerminal):
            self.sitting(answers=())
        self.nothing_written()
        with self.assertRaises(NoTerminal):                       # or it goes away in the middle
            self.sitting(self.submit(), answers=("", "yes"))
        self.nothing_written()

    def test_some_actions_only_and_a_second_sitting(self):
        self.sitting(self.submit())
        first = config.load_keys(self.ctx)
        self.assertEqual(self.sitting(self.submit(), wanted=["self-test"]), 0)
        now = config.load_keys(self.ctx)
        self.assertEqual(len(now), len(first) + 1)
        old = next(k.ref for k in first.values() if k.action == "self-test")
        self.assertIn("Older keys for the same actions still work: " + old, self.desk.text)
        self.assertIn("not on the list", self.sitting(wanted=["no-such"]))

    def test_an_owner_s_login_only_after_the_first_sitting(self):
        """The gate lets no other login through; root does not take its word for that."""
        config.save_owners(self.ctx, ["x@example.com"])

        def past_the_gate():
            w = json.loads((self.ctx.run / "enrol-window.json").read_text())
            rec = {"type": "enrol", "sitting": w["sitting"], "code": self.desk.code(), "label": "x",
                   "keys": [self.phone.key(a["action"], w["sitting"]) for a in w["actions"]],
                   "seen": {"login": "owner@example.com", "node": "phone", "node_id": "n1", "ip": PHONE_IP}}
            (self.ctx.run / "enrol" / "x").write_text(json.dumps(rec))
        self.assertIn("ten minutes", self.sitting(past_the_gate))
        self.assertIn("its login is not an owner", self.desk.text)
        self.assertEqual(config.load_keys(self.ctx), {})

    def test_the_window_closes_after_ten_minutes(self):
        self.assertIn("ten minutes passed", self.sitting())
        self.nothing_written()

    def test_a_kill_leaves_nothing_registered(self):
        class Killed(BaseException):
            pass

        def die():
            raise Killed
        with self.assertRaises(Killed):
            self.sitting(die)
        self.nothing_written()

    def test_two_sittings_at_once(self):
        def second():
            with self.assertRaises(state.Busy):
                enroll.enroll(self.ctx, [], self.desk.say)
        self.assertEqual(self.sitting(second, self.submit()), 0)

    def test_root_s_lock_is_free_while_it_waits(self):
        """A put-back that comes due while the owner looks for the phone runs on time."""
        def free():
            with state.lock(self.ctx):
                pass
        self.assertEqual(self.sitting(free, self.submit()), 0)
        with mock.patch.object(Desk, "ask", lambda desk, prompt: (free(), desk.asked.append(prompt),
                                                                  desk.answers.pop(0))[2]):
            self.assertEqual(self.sitting(self.submit()), 0)


class RefusedTest(EnrollCase):
    def refused(self, why, step):
        self.assertIn("ten minutes passed", self.sitting(step))
        self.assertIn(why, self.desk.text)
        self.nothing_written()

    def test_a_wrong_code_then_the_right_one(self):
        with mock.patch.object(enroll.secrets, "randbelow", return_value=42):
            self.assertEqual(self.sitting(self.submit(code="000043"), self.submit()), 0)
        self.assertIn("the pairing code is wrong", self.desk.text)
        self.assertEqual(self.desk.code(), "000042")

    def test_keys_that_are_not_right(self):
        cases = {"not made in this sitting": dict(extra={"challenge": canon.b64u_encode(bytes(32))}),
                 "not made on the key page": dict(origin="https://h.example"),
                 "belongs to another address": dict(rp="other.example"),
                 "not made by a registration": dict(typ="webauthn.get"),
                 "without the fingerprint": dict(flags=FLAGS & ~0x04),
                 "flags contradict": dict(flags=FLAGS & ~0x08),
                 "is not the one the phone made": dict(other_spki=True)}
        for why, how in cases.items():
            with self.subTest(why):
                self.setUp()
                self.refused(why, self.submit(**how))
        for how in (dict(extra={"crossOrigin": True}), dict(extra={"topOrigin": "https://x.example"})):
            with self.subTest(how=how):
                self.setUp()
                self.refused("not made on the key page", self.submit(**how))
        for how in (dict(flags=FLAGS & ~0x01), dict(flags=FLAGS & ~0x40)):
            with self.subTest(how=how):
                self.setUp()
                self.refused("without the fingerprint", self.submit(**how))
        self.setUp()
        self.refused("is not the one the phone made", self.submit(tail=b"\xa0"))       # bytes nobody announced

    def test_extensions_are_allowed_when_announced(self):
        self.assertEqual(self.sitting(self.submit(flags=FLAGS | 0x80, tail=b"\xa1\x01\x02")), 0)

    def test_one_key_for_every_action(self):
        self.refused("one key for every action", self.submit(change=lambda b: b["keys"].pop()))

    def test_the_same_key_twice(self):
        self.refused("there twice", self.submit(cid=b"same"))

    def test_a_key_that_is_registered_already(self):
        self.assertEqual(self.sitting(self.submit(cid=b"one"), wanted=["self-test"]), 0)
        self.assertIn("ten minutes", self.sitting(self.submit(cid=b"one"), wanted=["self-test"]))
        self.assertIn("registered already", self.desk.text)
        self.assertEqual(len(config.load_keys(self.ctx)), 1)

    def test_text_from_the_phone_cannot_draw_in_the_terminal(self):
        self.assertEqual(enroll.plain("a\x1b[2J\u202eb\n\x9b"), "a?[2J?b??")
        self.assertEqual(self.sitting(self.submit(label="Zoë \u202e x")), "ten minutes passed, so the registration is closed")
        self.setUp()
        self.assertEqual(self.sitting(self.submit(label="Zoë")), 0)
        self.assertTrue(self.desk.text.isascii())

    def test_too_many_tries(self):
        """Root counts for itself: 5 of one device, 15 in all."""
        def write(i, node):
            def step():
                rec = {"type": "enrol", "sitting": "A" * 43, "code": "1", "label": "x", "keys": [],
                       "seen": {"login": "l", "node": "n", "node_id": node, "ip": "i"}}
                (self.ctx.run / "enrol" / ("x%d" % i)).write_text(json.dumps(rec))
            return step
        self.assertIn("ten minutes", self.sitting(*[write(i, "one") for i in range(12)]))
        self.assertEqual(self.desk.text.count("was refused"), 5)
        self.assertIn("too many tries", self.sitting(*[write(i, "n%d" % (i % 4)) for i in range(20)]))
        self.nothing_written()

    def test_a_hostile_folder(self):
        """Links, pipes, garbage and what an earlier sitting left: nothing is followed, everything goes."""
        d = self.ctx.run / "enrol"
        (d / "old").write_text("{")

        def junk():
            self.assertFalse((d / "old").exists())
            os.symlink("/etc/passwd", d / "link")
            os.mkfifo(d / "pipe")
            (d / "folder").mkdir()
            (d / "garbage").write_text("{")
            (d / "big").write_bytes(b"x" * 20000)
        self.assertEqual(self.sitting(junk, self.submit()), 0)
        self.cleaned_up()

    def test_serve_or_the_files_changed(self):
        """Before the window opens, and again after both yeses: an operator could put another page at the address."""
        good = dict(self.ctx.cmd.answers)
        serve_ok(self.ctx, self.cfg, operator="user")
        self.assertIn("operator", self.sitting())
        self.ctx.cmd.answers = dict(good)

        def then_change():
            self.submit()()
            serve_ok(self.ctx, self.cfg, operator="user")
        self.assertIn("operator", self.sitting(then_change))
        self.nothing_written()
        self.ctx.cmd.answers = dict(good)
        os.chmod(self.ctx.etc / "config.json", 0o666)
        self.assertIn("not in order", self.sitting())


class CoseTest(unittest.TestCase):
    def test_real_phones(self):
        """Both of Chromium's registrations (ES256 and RS256) pass whole; one changed byte in the key does not."""
        need("cryptography")
        for name in ("chromium-es256", "chromium-rs256"):
            with self.subTest(name):
                doc = json.loads((FIXTURES / (name + ".json")).read_text())
                reg = doc["registration"]
                cfg = config.Config(rp_id=doc["rp_id"], origin=doc["origin"], keyport=4443, page_dir="/x", games=())
                client = json.loads(canon.b64u_decode(reg["clientDataJSON"])) if "clientDataJSON" in reg else None
                sitting = client["challenge"] if client else "A" * 43
                row = {"action": "self-test", "credentialId": reg["credentialId"], "publicKey": reg["publicKey"],
                       "alg": reg["alg"], "authenticatorData": reg["authenticatorData"],
                       "clientDataJSON": reg.get("clientDataJSON") or canon.b64u_encode(json.dumps(
                           {"type": "webauthn.create", "challenge": sitting, "origin": doc["origin"]}).encode())}
                key = enroll.check_key(row, sitting, cfg, b"u")
                self.assertEqual((key.be, key.claim, key.alg), (True, "synced", doc["alg"]))
                auth = bytearray(canon.b64u_decode(reg["authenticatorData"]))
                auth[-5] ^= 1
                with self.assertRaises(enroll.Bad):
                    enroll.check_key(dict(row, authenticatorData=canon.b64u_encode(auth)), sitting, cfg, b"u")


class WordsTest(unittest.TestCase):
    ROWS = [{"action": "b", "alg": -7, "credentialId": "AAAA", "publicKey": "BBBB", "clientDataJSON": "x"},
            {"action": "a", "alg": -257, "credentialId": "CCCC", "publicKey": "DDDD"}]

    def test_a_fixed_example(self):
        """The page computes the same words from the same input (tests/page checks it against this very example)."""
        want = json.loads((FIXTURES / "words.json").read_text())
        self.assertEqual(words.check_words(want["sitting"], want["keys"]), want["words"])

    def test_they_depend_on_everything_that_matters(self):
        base = words.check_words("A" * 43, self.ROWS)
        self.assertEqual(len(base), 5)
        self.assertEqual(words.check_words("A" * 43, self.ROWS[::-1]), base)
        for i, field, value in ((0, "action", "c"), (0, "alg", -257), (0, "credentialId", "AAAE"), (1, "publicKey", "DDDE")):
            rows = [dict(r) for r in self.ROWS]
            rows[i][field] = value
            self.assertNotEqual(words.check_words("A" * 43, rows), base, field)
        self.assertNotEqual(words.check_words("B" * 43, self.ROWS), base)

    def test_the_list(self):
        w = words.word_list()
        self.assertEqual((len(w), len({x[:4] for x in w})), (2048, 2048))
        self.assertTrue(all(x.isascii() and x.isalpha() and x.islower() for x in w))


class CliTest(EnrollCase):
    def test_enroll_from_the_command_line(self):
        with mock.patch.object(cli, "_say") as say, mock.patch("builtins.print"):
            self.assertEqual(cli.main(["enroll"], self.ctx), 1)                    # no terminal in this test
            self.assertIn("no terminal", say.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
