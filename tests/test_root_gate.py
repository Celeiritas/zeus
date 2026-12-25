"""zeus-root-gate: every rule for a request, in its order (design §16.4 step 5, contract §8c), on a real socket.

The real server runs in a thread; the client writes requests as Tailscale Serve does. Linux only (SO_PEERCRED,
O_TMPFILE, flock).
"""
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import root_support
from tests.root_support import (GateServer, PC_IP, PHONE_IP, SERVER_IP, Phone, good_tree, install_config, install_list,
                                need, read_answer, serve_ok, tailnet, whois)
from zeus_root import canon, config, logs, reach, runner, state
from zeus_root.ctx import CmdResult
from zeus_root_gate import calls, inbox, store, who, wire
from zeus_root_gate.refusal import RULES, Refused


class GateCase(unittest.TestCase):
    def setUp(self):
        need("linux", "cryptography")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = root_support.make_ctx(tmp.name, script_limit_s=10, undo_limit_s=10, lock_wait_s=0.2)
        install_list(self.ctx)
        self.cfg = install_config(self.ctx)
        good_tree(self.ctx)
        config.save_owners(self.ctx, ["owner@example.com"])
        serve_ok(self.ctx, self.cfg)
        tailnet(self.ctx, {PHONE_IP: whois(), PC_IP: whois("nPC2CNTRL", "pc"),
                           "192.0.2.30": whois("nGUEST3CNTRL", "guest", "guest@example.com")})
        self.folder = Path(tmp.name) / "gate"
        self.folder.mkdir(mode=0o700)
        self.bt = Phone(self.ctx)
        self.nonces = {}
        self.self_test = Phone(self.ctx, action="self-test")
        self.pc = Phone(self.ctx, action="self-test", node_id="nPC2CNTRL")
        self.close_ports = Phone(self.ctx, action="close-media-lan")
        self.gate = self.server()

    def server(self, **gate):
        s = GateServer(self.ctx, self.folder, **gate)
        self.addCleanup(s.close)
        return s

    def refused(self, rule, answer):
        status, obj = answer
        self.assertEqual((status, obj), (RULES[rule][0], {"ok": False, "msg": RULES[rule][1]}), rule)

    def ok(self, answer):
        self.assertEqual(answer[0], 200, answer)
        return answer[1]

    def inbox(self, folder="inbox"):
        return sorted(p.name for p in (self.ctx.run / folder).iterdir())

    def begin(self, action="restart-bluetooth", **over):
        return self.ok(self.gate.call("begin", {"action": action}, **over))

    def approved(self, phone=None, action="restart-bluetooth"):
        """begin and finish as the phone does them; the run id."""
        body = (phone or self.bt).answer(self.begin(action))
        run = self.ok(self.gate.call("finish", body))["run"]
        self.nonces[run] = body["nonce"]
        return run

    def reach(self, run, **over):
        return self.gate.call("reach", {"nonce": self.nonces.get(run, run)}, **over)

    def runner(self):
        self.assertEqual(runner.start(self.ctx), 0)

    def lines(self):
        return [obj for _, _, obj, _ in logs.iter_run_lines(self.ctx)]


class PeerTest(GateCase):
    """5a: whoever connected is root (here: the account that plays root). The first layer, a socket file only root can
    open, is the unit's: tests/units/run.sh and tests/units/tailscale.sh show it for real."""

    def test_the_wrong_account_is_refused_before_anything_is_read(self):
        self.ctx.root_uid = os.getuid() + 1
        self.refused("peer", self.gate.call("history"))
        self.assertEqual(self.gate.request("/nothing", method="GET")[0], 403)       # 5a comes before 5b
        with self.gate.connect() as s:
            self.assertEqual(read_answer(s)[0], 403)                                # and before the first byte

    def test_a_real_program_of_another_account(self):
        """The second layer alone: the file is opened up to everybody, and the gate still refuses."""
        if os.geteuid() != 0:
            self.skipTest("needs root to become another account")
        os.chmod(os.path.dirname(self.gate.path), 0o755)
        code = ("import socket; s=socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(%r)\n"
                "print(s.recv(4096).decode().splitlines()[0])" % self.gate.path)

        def nobody():
            return subprocess.run([sys.executable, "-I", "-c", code], user=65534, group=65534, extra_groups=[],
                                  capture_output=True, text=True, cwd="/")
        os.chmod(self.gate.path, 0o600)
        self.assertIn("Permission denied", nobody().stderr)
        os.chmod(self.gate.path, 0o666)
        out = nobody()
        self.assertEqual(out.stdout.strip(), "HTTP/1.1 403 Forbidden", out.stderr)

    def test_the_account_is_the_one_that_connected(self):
        """Also after the other end closed: the kernel keeps what it noted."""
        a, b = socket.socketpair()
        self.addCleanup(b.close)
        self.assertEqual(who.peer_uid(b), os.getuid())
        a.close()
        self.assertEqual(who.peer_uid(b), os.getuid())

    def test_a_socket_without_an_account_is_nobody(self):
        """A TCP connection has none: the kernel answers -1 for it, which is never root."""
        with socket.create_server(("127.0.0.1", 0)) as listener, \
                socket.create_connection(listener.getsockname()) as c:
            conn, _ = listener.accept()
            with conn:
                self.assertNotEqual(who.peer_uid(conn), 0)
                self.assertNotEqual(who.peer_uid(c), 0)


class RequestTest(GateCase):
    """5b to 5e: method, path, size, origin, content type, the answer's headers, the body."""

    def test_the_good_request(self):
        for path in ("/history", "/api/history"):
            status, headers, body = self.gate.request(path, {})
            self.assertEqual((status, json.loads(body)), (200, {"lines": [], "unsolved": []}))
        self.assertEqual(sorted(headers), sorted([
            ("Content-Type", "application/json"), ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
            ("Content-Length", str(len(body))), ("Connection", "close")]))

    def test_every_answer_has_the_three_headers_and_no_cors(self):
        """5d, for a yes, for every kind of no, and for a browser that asks for permission first."""
        ask = {"Access_Control_Request_Method": "POST", "Access_Control_Request_Headers": "content-type"}
        answers = [self.gate.request("/history", {}), self.gate.request("/history", {}, method="OPTIONS", **ask),
                   self.gate.request("/history", {}, method="GET"), self.gate.request("/x", {}),
                   self.gate.request("/history", {}, Origin="https://evil.example", **ask),
                   self.gate.request("/history", {}, Origin="null"), self.gate.request("/history", b"{"),
                   self.gate.request("/history", {}, X_Forwarded_For=None),
                   self.gate.request("/finish", {"nonce": "x"}), self.gate.raw(b"nonsense\r\n\r\n")]
        self.ctx.root_uid += 1
        answers.append(self.gate.request("/history", {}))
        self.assertEqual([a[0] for a in answers], [200, 405, 405, 404, 403, 403, 400, 403, 400, 400, 403])
        for status, headers, body in answers:
            h = {k.lower(): v for k, v in headers}
            self.assertEqual((h["content-type"], h["cache-control"], h["x-content-type-options"]),
                             ("application/json", "no-store", "nosniff"))
            self.assertFalse([k for k in h if k.startswith("access-control") or k == "set-cookie"], h)
            if status != 200:
                obj = json.loads(body)
                self.assertEqual((set(obj), obj["ok"]), ({"ok", "msg"}, False))
                self.assertRegex(obj["msg"], r"^[A-Z][^\n]{5,120}\.$")

    def test_methods(self):
        for method in ("GET", "HEAD", "OPTIONS", "PUT", "DELETE", "PATCH", "TRACE", "CONNECT", "post", "FOO"):
            with self.subTest(method):
                status, headers, body = self.gate.request("/begin", {"action": "self-test"}, method=method)
                self.assertEqual((status, dict(headers).get("Allow")), (405, "POST"))
        self.assertEqual(self.gate.store.read()["begins"], {})

    def test_paths(self):
        for path in ("/", "/api", "/api/", "/api/api/begin", "/begin/", "/begin?x=1", "/begin#x", "//begin", "/Begin",
                     "/api/../begin", "/%62egin", "/enroll", "/__class__", "https://h.example:4443/api/begin", "begin"):
            with self.subTest(path):
                self.assertEqual(self.gate.request(path, {"action": "self-test"})[0], 404)

    def test_lengths(self):
        body = b'{"action":"self-test"}'
        cases = {"none": (None, 411), "twice": (["22", "22"], 411), "two different": (["22", "0"], 411),
                 "a list": ("22, 22", 411), "negative": ("-1", 411), "plus": ("+22", 411), "hex": ("0x16", 411),
                 "empty": ("", 411), "words": ("many", 411), "one too big": ("16385", 413),
                 "huge": ("9" * 10, 413), "huger": ("9" * 400, 411), "unicode digits": ("\u00b2\u00b2", 411)}
        for what, (length, status) in cases.items():
            with self.subTest(what):
                self.assertEqual(self.gate.request("/begin", body, Content_Length=length)[0], status)
        self.assertEqual(self.gate.request("/begin", b" " * (16384 - len(body)) + body)[0], 200)   # exactly 16 KB

    def test_chunked_bodies(self):
        chunked = b'16\r\n{"action":"self-test"}\r\n0\r\n\r\n'
        for te in ("chunked", "gzip, chunked", "identity", "", "Chunked"):
            for length in (None, "22"):                        # with a length too: the smuggler's pair
                with self.subTest(te=te, length=length):
                    self.assertEqual(self.gate.request("/begin", chunked, Transfer_Encoding=te,
                                                       Content_Length=length)[0], 411)

    def test_origins(self):
        good = GateServer.ORIGIN
        for origin in (None, "", "null", "https://h.example", "https://h.example:443", "https://h.example:4444",
                       "http://h.example:4443", "https://H.example:4443", good + "/", good + " https://x.example",
                       "https://evil.example", "https://h.example.evil.example:4443", "https://x@h.example:4443",
                       [good, good], [good, "https://evil.example"], "*"):
            with self.subTest(origin=origin):
                self.refused("origin", self.gate.call("begin", {"action": "self-test"}, Origin=origin))
        self.assertEqual(self.gate.store.read()["begins"], {})

    def test_fetch_site(self):
        for site, ok in ((None, True), ("same-origin", True), ("same-site", False), ("cross-site", False),
                         ("none", False), ("", False), (["same-origin", "same-origin"], False)):
            with self.subTest(site=site):
                answer = self.gate.call("history", Sec_Fetch_Site=site)
                self.ok(answer) if ok else self.refused("origin", answer)

    def test_content_types(self):
        for kind, ok in (("application/json", True), ("application/json; charset=utf-8", True),
                         ("Application/JSON;charset=UTF-8", True), (None, False), ("text/plain", False),
                         ("application/x-www-form-urlencoded", False), ("multipart/form-data; boundary=x", False),
                         ("application/json; charset=utf-16", False), ("application/json, text/plain", False),
                         ("application/jsonx", False), ("text/plain; application/json", False),
                         (["application/json", "application/json"], False)):
            with self.subTest(kind=kind):
                answer = self.gate.call("history", Content_Type=kind)
                self.ok(answer) if ok else self.refused("content-type", answer)

    def test_a_refusal_on_the_headers_does_not_wait_for_the_body(self):
        """5c: refused before the body is read, so a body that never comes changes nothing."""
        head = "\r\n".join(["POST /begin HTTP/1.1"] + ["%s: %s" % kv for kv in self.gate.headers(
            b"x" * 100, Origin="https://evil.example")]).encode() + b"\r\n\r\n"
        t0 = time.monotonic()
        with self.gate.connect(5) as s:
            s.sendall(head)
            self.assertEqual(s.recv(12), b"HTTP/1.1 403")
        self.assertLess(time.monotonic() - t0, 2)

    def test_heads_that_are_not_clean(self):
        good = "\r\n".join(["POST /history HTTP/1.1"] + ["%s: %s" % kv for kv in self.gate.headers(b"{}")])
        cases = {"bare newlines": good.replace("\r\n", "\n") + "\r\n\r\n{}", "a folded header": good + "\r\n x\r\n\r\n{}",
                 "a space before the colon": good + "\r\nOrigin : x\r\n\r\n{}", "no colon": good + "\r\nx\r\n\r\n{}",
                 "a NUL": good + "\r\nX: a\0b\r\n\r\n{}", "a lone CR": good + "\r\nX: a\rOrigin: b\r\n\r\n{}",
                 "a lone LF": good + "\r\nX: a\nOrigin: b\r\n\r\n{}", "a DEL": good + "\r\nX: \x7f\r\n\r\n{}",
                 "HTTP/2": good.replace("HTTP/1.1", "HTTP/2.0", 1) + "\r\n\r\n{}", "HTTP/0.9": "POST /history\r\n\r\n",
                 "101 headers": good + "".join("\r\nX-%d: 1" % i for i in range(94)) + "\r\n\r\n{}",
                 "33 KB": good + "\r\nX: " + "a" * 33000 + "\r\n\r\n{}", "an empty name": good + "\r\n: x\r\n\r\n{}",
                 "a tab in the request line": good.replace(" ", "\t", 1) + "\r\n\r\n{}"}
        for what, text in cases.items():
            with self.subTest(what):
                self.assertEqual(self.gate.raw(text.encode("latin-1"))[0], 400)
        self.assertEqual(self.gate.raw((good + "\r\n\r\n{}").encode())[0], 200)

    def test_a_head_and_a_body_in_small_pieces(self):
        body = json.dumps({"action": "self-test"}).encode()
        data = "\r\n".join(["POST /api/begin HTTP/1.1"] + ["%s: %s" % kv for kv in self.gate.headers(body)]).encode()
        with self.gate.connect(5) as s:
            for i in range(0, len(data + b"\r\n\r\n" + body), 7):
                s.sendall((data + b"\r\n\r\n" + body)[i:i + 7])
            self.assertEqual(read_answer(s)[0], 200)

    def test_bodies(self):
        cases = {"empty": b"", "not JSON": b"{", "a list": b"[]", "null": b"null", "a string": b'"begin"',
                 "no key": b"{}", "an extra key": b'{"action":"self-test","x":1}',
                 "a repeated key": b'{"action":"self-test","action":"self-test"}',
                 "repeated inside": b'{"action":"check-key","params":{"key":"a","key":"b"}}',
                 "a wrong type": b'{"action":1}', "params a list": b'{"action":"self-test","params":[]}',
                 "two objects": b'{"action":"self-test"}{}', "a BOM": b'\xef\xbb\xbf{"action":"self-test"}',
                 "NaN": b'{"action":NaN}', "a lone surrogate": b'{"action":"\\ud800"}', "latin-1": b'{"action":"\xe9"}',
                 "deep": b'{"action":' + b"[" * 4000 + b"]" * 4000 + b"}"}
        for what, body in cases.items():
            with self.subTest(what):
                self.refused("body", self.gate.call("begin", body))
        for call, body in (("history", {"x": 1}), ("result", {"run": "r" + "0" * 20, "x": 1}), ("result", {"run": None}),
                           ("reach", {}), ("finish", {}), ("finish", {"nonce": "A" * 43}), ("enrol", {"code": "123456"})):
            with self.subTest(call=call, body=body):
                self.refused("body", self.gate.call(call, body))
        self.assertEqual(self.gate.store.read()["begins"], {})

    def test_bytes_after_the_body_are_not_a_second_request(self):
        one = "\r\n".join(["POST /history HTTP/1.1"] + ["%s: %s" % kv for kv in self.gate.headers(b"{}")]).encode()
        status, _, body = self.gate.raw((one + b"\r\n\r\n{}") * 2)
        self.assertEqual((status, body), (200, b'{"lines":[],"unsolved":[]}'))

    def test_the_order_of_the_rules(self):
        """A request that breaks every rule is told the first; each repair shows the next (design: 'in this order')."""
        broken = dict(Transfer_Encoding="chunked", Content_Length="99999", Origin="https://evil.example",
                      Content_Type="text/plain", X_Forwarded_For=None, Tailscale_User_Login=None)
        steps = [("method", {}), ("path", {}), ("chunked", {"Transfer_Encoding": None}), ("size", {"Content_Length": "1"}),
                 ("origin", {"Origin": GateServer.ORIGIN}), ("content-type", {"Content_Type": "application/json"}),
                 ("body", {}), ("identity", {"X_Forwarded_For": "192.0.2.30", "Tailscale_User_Login": "guest@example.com"}),
                 ("owner", {"X_Forwarded_For": PHONE_IP, "Tailscale_User_Login": "owner@example.com"})]
        method, path, body = "GET", "/nothing", b"x"
        for rule, repair in steps:
            with self.subTest(rule):
                status, _, data = self.gate.request(path, body, method=method, **broken)
                self.assertEqual((status, json.loads(data)["msg"]), RULES[rule])
            broken.update(repair)
            if rule == "method":
                method = "POST"
            elif rule == "path":
                path = "/begin"
            elif rule == "body":
                body = b'{"action":"no-such-action"}'
                broken.pop("Content_Length")
        broken.pop("Transfer_Encoding")
        for _ in range(store.BEGIN_MAX):                                                    # then 5h, and the call itself
            self.refused("action", self.gate.call("begin", {"action": "no-such-action"}))
        self.refused("rate", self.gate.call("begin", {"action": "no-such-action"}))


class IdentityTest(GateCase):
    """5f and 5g: who is asking, and from which device."""

    def test_headers_missing_or_doubled(self):
        cases = {"no login": {"Tailscale_User_Login": None}, "an empty login": {"Tailscale_User_Login": ""},
                 "two logins": {"Tailscale_User_Login": ["owner@example.com"] * 2},
                 "two different": {"Tailscale_User_Login": ["guest@example.com", "owner@example.com"]},
                 "a login with a space": {"Tailscale_User_Login": "owner@example.com x"},
                 "an encoded login": {"Tailscale_User_Login": "=?utf-8?q?owner=C3=A9?= x"},
                 "no address": {"X_Forwarded_For": None}, "an empty address": {"X_Forwarded_For": ""},
                 "two headers": {"X_Forwarded_For": [PHONE_IP, PHONE_IP]},
                 "two addresses": {"X_Forwarded_For": PHONE_IP + ", " + PHONE_IP},
                 "a port": {"X_Forwarded_For": PHONE_IP + ":80"}, "a name": {"X_Forwarded_For": "phone"},
                 "an option": {"X_Forwarded_For": "--help"}, "an octal": {"X_Forwarded_For": "0300.0.2.9"},
                 "Funnel": {"Tailscale_Funnel_Request": "?1"}}
        for what, over in cases.items():
            with self.subTest(what):
                self.refused("identity", self.gate.call("history", **over))
        asked = [c[-1] for c in self.ctx.cmd.calls if "whois" in c]
        self.assertEqual(asked, [])                                  # nothing odd ever reached a command line

    def test_the_server_s_own_addresses(self):
        """A program on the server that goes through Serve's front door comes from an address of the server."""
        for ip in ("127.0.0.1", "127.9.9.9", "::1", "::ffff:127.0.0.1", "0.0.0.0", "::", SERVER_IP, "::ffff:" + SERVER_IP,
                   "2001:db8:5::1", "198.51.100.7", "2001:db8::1", "2001:0db8:0:0::1", "fe" + "80::1%eth0"):
            self.ctx.cmd.answers[("/usr/bin/tailscale", "whois", "--json", ip)] = CmdResult(0, whois(), "")
            with self.subTest(ip):
                self.refused("identity", self.gate.call("history", X_Forwarded_For=ip))

    def test_own_addresses_that_cannot_be_read_refuse(self):
        def broken(what):
            if what == "tailscale fails":
                self.ctx.cmd.answers[("/usr/bin/tailscale", "ip")] = CmdResult(1, "", "stopped")
            elif what == "tailscale says nothing":
                self.ctx.cmd.answers[("/usr/bin/tailscale", "ip")] = CmdResult(0, "\n", "")
            elif what == "tailscale says something else":
                self.ctx.cmd.answers[("/usr/bin/tailscale", "ip")] = CmdResult(0, "stopped\n", "")
            elif what == "no table":
                os.unlink(self.ctx.proc / "net" / "fib_trie")
            else:
                (self.ctx.proc / "net" / "fib_trie").write_text("Main:\n")
        for what in ("tailscale fails", "tailscale says nothing", "tailscale says something else", "no table", "empty"):
            with self.subTest(what):
                tailnet(self.ctx)
                broken(what)
                self.refused("identity", self.server().call("history"))
        tailnet(self.ctx)
        os.unlink(self.ctx.proc / "net" / "if_inet6")                 # IPv6 switched off: not an error
        self.ok(self.server().call("history"))

    def test_the_device_must_belong_to_the_login(self):
        ip = "192.0.2.77"
        key = ("/usr/bin/tailscale", "whois", "--json", ip)
        good = json.loads(whois())
        cases = {"nobody there": CmdResult(1, "", "peer not found"), "a timeout": CmdResult(124, "", ""),
                 "another user's device": CmdResult(0, whois(login="guest@example.com"), ""),
                 "a tagged device": CmdResult(0, whois(Tags=["tag:server"]), ""),
                 "a tagged device's login": CmdResult(0, whois(login="tagged-devices"), ""),
                 "no JSON": CmdResult(0, "phone", ""), "a list": CmdResult(0, "[]", ""), "empty": CmdResult(0, "", ""),
                 "no node": CmdResult(0, json.dumps({"UserProfile": good["UserProfile"]}), ""),
                 "a null node": CmdResult(0, json.dumps(dict(good, Node=None)), ""),
                 "no user": CmdResult(0, json.dumps(dict(good, UserProfile=None)), ""),
                 "an empty id": CmdResult(0, whois(node_id=""), ""), "an id with a space": CmdResult(0, whois(node_id="a b"), ""),
                 "a number for an id": CmdResult(0, whois(node_id=7), ""), "a name with a newline": CmdResult(0, whois(name="a\nb"), "")}
        for what, res in cases.items():
            self.ctx.cmd.answers[key] = res
            with self.subTest(what):
                self.refused("identity", self.gate.call("history", X_Forwarded_For=ip))
        self.ctx.cmd.answers[key] = CmdResult(0, whois(), "")
        self.ok(self.gate.call("history", X_Forwarded_For=ip))
        self.ok(self.gate.call("history", X_Forwarded_For="::ffff:" + ip))

    def test_a_program_that_writes_a_login_by_hand_is_pinned_to_its_device(self):
        self.refused("identity", self.gate.call("history", X_Forwarded_For="192.0.2.30"))     # the guest's device

    def test_the_owner_check_on_every_call(self):
        guest = {"X_Forwarded_For": "192.0.2.30", "Tailscale_User_Login": "guest@example.com"}
        bodies = {"begin": {"action": "self-test"}, "finish": self.bt.answer(self.begin()), "result": {},
                  "reach": {"nonce": "A" * 43}, "history": {}, "enrol": {}}
        self.assertEqual(set(bodies), set(wire.PATHS))
        for owners in (["owner@example.com"], []):
            config.save_owners(self.ctx, owners)
            for call, body in bodies.items():
                with self.subTest(call=call, owners=owners):
                    first_sitting = call == "enrol" and not owners
                    self.refused("window" if first_sitting else "owner", self.gate.call(call, body, **guest))
        config.save_owners(self.ctx, ["owner@example.com"])
        for _ in range(30):                                   # a stranger's tries never use up the owner's
            self.refused("owner", self.gate.call("begin", {"action": "self-test"}, **guest))
        self.begin()

    def test_files_of_root_that_do_not_read_refuse(self):
        for name in ("config.json", "owners.json", "actions.json", "keys.json"):
            path = self.ctx.etc / name
            good = path.read_bytes()
            for bad in (b"{", b"[]", good.replace(b'"', b"'", 1)):
                with self.subTest(name=name, bad=bad[:5]):
                    path.write_bytes(bad)
                    self.refused("files", self.gate.call("begin", {"action": "restart-bluetooth"}))
            path.write_bytes(good)
        self.begin()


class BeginTest(GateCase):
    def test_the_answer(self):
        """Exactly the fields of contract 8c, and the very challenge root will compute."""
        a = self.begin()
        self.assertEqual(set(a), {"nonce", "exp", "list", "origin", "challenge", "rpId", "allowCredentials",
                                  "userVerification", "timeout"})
        _, sha = config.load_actions(self.ctx)
        self.assertEqual((a["list"], a["origin"], a["rpId"], a["userVerification"], a["timeout"]),
                         (sha, GateServer.ORIGIN, "h.example", "required", 60000))
        self.assertEqual(a["allowCredentials"], [{"type": "public-key", "id": canon.b64u_encode(self.bt.key.id)}])
        self.assertTrue(canon.valid_nonce(a["nonce"]))
        self.assertEqual(a["challenge"], canon.b64u_encode(canon.challenge(
            "restart-bluetooth", {}, sha, a["nonce"], a["exp"], GateServer.ORIGIN)))
        now = self.ctx.now()
        self.assertTrue(now < a["exp"] <= now + 180)
        self.assertNotEqual(self.begin()["nonce"], a["nonce"])

    def test_only_this_action_s_keys_of_this_device(self):
        Phone(self.ctx, node_id="nPC2CNTRL")                                  # the same action on another device
        revoked = Phone(self.ctx).key
        keys = config.load_keys(self.ctx)
        keys[revoked.ref] = root_support.make_key(**dict(revoked.__dict__, revoked="2026-11-13T08:00:00+00:00"))
        config.save_keys(self.ctx, keys)
        self.assertEqual([c["id"] for c in self.begin()["allowCredentials"]], [canon.b64u_encode(self.bt.key.id)])
        self.assertEqual([c["id"] for c in self.begin("close-media-lan")["allowCredentials"]],
                         [canon.b64u_encode(self.close_ports.key.id)])
        self.refused("key", self.gate.call("begin", {"action": "restart-resolved"}))

    def test_a_device_without_keys_gets_none(self):
        """Never an empty list: to a phone that means "any passkey of this host"."""
        self.refused("key", self.gate.call("begin", {"action": "close-media-lan"}, X_Forwarded_For=PC_IP))
        self.assertEqual(self.gate.store.read()["issued"], {})
        self.assertEqual(self.inbox(), [])

    def test_unknown_actions(self):
        for name in ("no-such", "", "../etc", "restart-bluetooth.sh", "Restart-Bluetooth", "a" * 5000):
            with self.subTest(name=name[:30]):
                self.setUp()
                self.refused("action", self.gate.call("begin", {"action": name}))
        self.refused("body", self.gate.call("begin", {"action": "self-test", "params": {"key": "0" * 16}}))

    def test_check_key(self):
        ref = self.bt.key.ref
        a = self.ok(self.gate.call("begin", {"action": "check-key", "params": {"key": ref}}))
        self.assertEqual(a["allowCredentials"], [{"type": "public-key", "id": canon.b64u_encode(self.bt.key.id)}])
        run = self.ok(self.gate.call("finish", self.bt.answer(a, action="check-key")))["run"]
        self.runner()
        self.assertEqual(self.lines()[-1]["outcome"], "key-checked")
        self.assertEqual(self.ok(self.gate.call("result", {"run": run}))["state"], "done")
        for params, rule in (({}, "body"), ({"key": 1}, "key"), ({"key": "0" * 16}, "key"), ({"key": ref, "x": 1}, "body")):
            with self.subTest(params=params):
                self.refused(rule, self.gate.call("begin", {"action": "check-key", "params": params}))
        self.refused("key", self.gate.call("begin", {"action": "check-key", "params": {"key": ref}}, X_Forwarded_For=PC_IP))

    def test_a_game(self):
        d = self.ctx.proc / "4242"
        d.mkdir()
        (d / "cmdline").write_bytes(b"/usr/bin/gamescope\0--\0steam")
        self.refused("game", self.gate.call("begin", {"action": "restart-bluetooth"}))
        self.begin("self-test")                       # an entry without the game check, as root has it

    def test_ten_in_ten_minutes_per_device(self):
        t0 = self.ctx.now.t
        for i in range(10):
            self.ctx.now.t = t0 + i
            self.begin()
        self.refused("rate", self.gate.call("begin", {"action": "restart-bluetooth"}))
        self.begin("self-test", X_Forwarded_For=PC_IP)                # another device has its own count
        self.assertEqual(store.device_key(who.Caller("a@example.com", "x", "n1", "")), "n1 a@example.com")
        self.gate.close()
        self.gate = self.server()                                    # and an idle exit forgets nothing
        self.refused("rate", self.gate.call("begin", {"action": "restart-bluetooth"}))
        self.ctx.now.t = t0 + 600
        self.begin()
        self.refused("rate", self.gate.call("begin", {"action": "restart-bluetooth"}))

    def test_a_clock_set_back_holds_the_count_at_most_its_own_length(self):
        for _ in range(10):
            self.begin()
        self.ctx.now.t -= 86400
        self.refused("rate", self.gate.call("begin", {"action": "restart-bluetooth"}))
        self.ctx.now.t += 1
        self.ctx.now.t += 600
        self.begin()

    def test_exp_always_goes_up(self):
        """Two presses in one second: root refuses the older of two tries signed with one key, so each gets a later
        exp, and none is ever past root's 180 s."""
        got = [self.begin()["exp"] for _ in range(10)]
        self.assertEqual(got, sorted(set(got)))
        self.assertLessEqual(got[-1], self.ctx.now() + 180)

    def test_exp_after_a_clock_set_back(self):
        self.begin()
        self.ctx.now.t -= 3600
        self.assertEqual(self.begin()["exp"], int(self.ctx.now()) + 170)

    def test_two_presses_and_root_takes_the_second(self):
        first, second = self.begin(), self.begin()
        a, b = self.bt.answer(first), self.bt.answer(second)
        run = self.ok(self.gate.call("finish", b))["run"]
        self.runner()
        self.assertEqual(logs.read_result(self.ctx, run)["state"], "done")
        late = self.ok(self.gate.call("finish", a))["run"]
        self.runner()
        self.assertEqual([x.get("reason") for x in self.lines()], [None, "older-than-last"])
        self.assertEqual(self.ok(self.gate.call("result", {"run": late}))["class"], "not-counted")


class FinishTest(GateCase):
    def test_the_record_is_the_one_root_takes(self):
        began = self.begin()
        body = self.bt.answer(began)
        answer = self.ok(self.gate.call("finish", body))
        self.assertEqual(answer, {"run": canon.run_id(began["nonce"])})
        self.assertEqual(self.inbox(), ["run-" + answer["run"]])
        path = self.ctx.run / "inbox" / ("run-" + answer["run"])
        st = os.lstat(path)
        self.assertEqual((stat.S_ISREG(st.st_mode), stat.S_IMODE(st.st_mode), st.st_nlink), (True, 0o600, 1))
        rec = runner.parse_record(path.read_bytes())
        self.assertEqual(rec, dict(body, type="run", action="restart-bluetooth", params={}, list=began["list"],
                                   exp=began["exp"], seen={"login": "owner@example.com", "node": "phone",
                                                           "node_id": "nTEST1CNTRL", "ip": PHONE_IP}))
        self.runner()
        line = self.lines()[-1]
        self.assertEqual((line["outcome"], line["run"]), ("done", answer["run"]))
        res = self.ok(self.gate.call("result", {"run": answer["run"]}))
        self.assertEqual((set(res), res["state"]), (set(logs.RESULT_KEYS) | {"steps"}, "done"))

    def test_a_repeat_writes_nothing(self):
        body = self.bt.answer(self.begin())
        first = self.ok(self.gate.call("finish", body))
        self.assertEqual(self.ok(self.gate.call("finish", body)), first)
        self.assertEqual(len(self.inbox()), 1)
        self.runner()
        self.assertEqual(self.ok(self.gate.call("finish", body)), first)
        self.ctx.now.t += 1000                                      # a late resend, after an idle exit
        self.gate.close()
        self.gate = self.server()
        self.assertEqual(self.ok(self.gate.call("finish", body)), first)
        self.assertEqual(self.inbox(), [])
        self.runner()
        self.assertEqual(len(self.lines()), 1)

    def test_nonces_of_others(self):
        """Another device of the owner, another login, a nonce nobody issued: refused, and nothing reaches root."""
        body = self.bt.answer(self.begin())
        self.refused("nonce", self.gate.call("finish", body, X_Forwarded_For=PC_IP))
        self.refused("nonce", self.gate.call("finish", dict(body, nonce=canon.b64u_encode(os.urandom(32)))))
        for nonce in ("", "x", "A" * 43 + "=", "../../x"):
            self.refused("nonce", self.gate.call("finish", dict(body, nonce=nonce)))
        config.save_owners(self.ctx, ["owner@example.com", "guest@example.com"])
        self.refused("nonce", self.gate.call("finish", body, X_Forwarded_For="192.0.2.30",
                                             Tailscale_User_Login="guest@example.com"))
        self.assertEqual(self.inbox(), [])
        self.ok(self.gate.call("finish", body))                     # the tries of others did not spend it

    def test_the_same_device_under_another_login(self):
        body = self.bt.answer(self.begin())
        config.save_owners(self.ctx, ["owner@example.com", "guest@example.com"])
        self.ctx.cmd.answers[("/usr/bin/tailscale", "whois", "--json", PHONE_IP)] = CmdResult(
            0, whois(login="guest@example.com"), "")
        self.refused("nonce", self.gate.call("finish", body, Tailscale_User_Login="guest@example.com"))

    def test_too_late(self):
        began = self.begin()
        body = self.bt.answer(began)
        self.ctx.now.t = began["exp"]
        self.refused("expired", self.gate.call("finish", body))
        self.ctx.now.t = began["exp"] - 0.5
        self.ok(self.gate.call("finish", body))

    def test_a_clock_set_back_does_not_bring_a_try_back(self):
        body = self.bt.answer(self.begin())
        self.ctx.now.t -= 3600
        self.refused("nonce", self.gate.call("finish", body))

    def test_a_key_that_was_not_offered(self):
        began = self.begin()
        self.refused("credential", self.gate.call("finish", self.close_ports.answer(began, action="restart-bluetooth")))
        self.refused("credential", self.gate.call("finish", dict(self.bt.answer(began), credentialId="AAAA")))
        self.assertEqual(self.inbox(), [])

    def test_fields_that_are_not_base64url(self):
        body = self.bt.answer(self.begin())
        for field in ("credentialId", "clientDataJSON", "authenticatorData", "signature", "userHandle"):
            for bad in ("a+b/", "AB=", "A", "AB", "\u00e9"):
                with self.subTest(field=field, bad=bad):
                    self.refused("body", self.gate.call("finish", dict(body, **{field: bad})))
        self.assertEqual(self.inbox(), [])
        self.ok(self.gate.call("finish", dict(body, userHandle=None)))              # root says no to that, not the gate

    def test_a_record_too_big_for_root_is_never_written(self):
        """Root would quarantine it and wake the owner. The body fits into 16 KB, the record around it does not."""
        body = self.bt.answer(self.begin())
        body["clientDataJSON"] = canon.b64u_encode(b"x" * 11850)
        self.assertLessEqual(len(json.dumps(body)), wire.BODY_MAX)
        self.refused("size", self.gate.call("finish", body))
        self.assertEqual(self.inbox(), [])

    def test_the_gate_never_judges_a_signature(self):
        began = self.begin()
        self.ok(self.gate.call("finish", self.bt.answer(began, bad_sig=True)))
        self.runner()
        self.assertEqual((self.lines()[-1]["reason"], self.lines()[-1]["class"]), ("signature", "counted"))

    def test_root_not_answering(self):
        for i in range(inbox.WAITING_MAX):
            (self.ctx.run / "inbox" / ("x%d" % i)).write_bytes(b"")
        body = self.bt.answer(self.begin())
        self.refused("waiting", self.gate.call("finish", body))
        for p in (self.ctx.run / "inbox").iterdir():
            p.unlink()
        self.ok(self.gate.call("finish", body))

    def test_nothing_ran_is_never_said_about_a_run_that_ran(self):
        """The note was lost (a full disk, a kill), root's answer was not."""
        body = self.bt.answer(self.begin())
        with mock.patch.object(store.state, "write_file", side_effect=OSError(28, "full")):
            run = self.ok(self.gate.call("finish", body))["run"]          # root has it, so the page gets its run
        self.runner()
        self.ctx.now.t += 171
        self.assertEqual(self.ok(self.gate.call("finish", body))["run"], run)
        self.assertEqual(self.inbox(), [])
        (self.folder / "state.json").unlink()
        status, answer = self.gate.call("finish", body)
        self.assertNotIn("Nothing ran", answer["msg"])
        for rule in ("files", "nonce", "expired", "run", "failed", "waiting"):
            self.assertNotIn("Nothing ran", RULES[rule][1])

    def test_two_finishes_at_once_make_one_record(self):
        body = self.bt.answer(self.begin())
        got = []
        threads = [threading.Thread(target=lambda: got.append(self.gate.call("finish", body))) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual({(s, a["run"]) for s, a in got}, {(200, canon.run_id(body["nonce"]))})
        self.assertEqual(len(self.inbox()), 1)


class Killed(BaseException):
    """The gate's process dies here."""


class KillTest(GateCase):
    """The gate killed between any two steps: root gets a whole record or none, and a resend repairs the rest."""

    def finish_directly(self, body):
        cfg = config.load_config(self.ctx)
        me = who.Caller("owner@example.com", "phone", "nTEST1CNTRL", PHONE_IP)
        return calls.Calls(self.ctx, store.Store(self.folder, self.ctx.now), cfg).finish(me, body)

    def test_killed_at_each_step_of_a_finish(self):
        real_write, real_link = os.write, os.link

        def half(fd, data):
            real_write(fd, bytes(data)[:10])
            raise Killed
        steps = {"before the file": mock.patch.object(inbox, "put", side_effect=Killed),
                 "in the middle of the record": mock.patch.object(inbox.os, "write", half),
                 "before it gets its name": mock.patch.object(inbox.os, "link", side_effect=Killed),
                 "before it is noted": mock.patch.object(store.state, "write_file", side_effect=Killed),
                 "before the note is in place": mock.patch.object(state.os, "replace", side_effect=Killed)}
        for root_was_quick in (False, True):
            for what, kill in steps.items():
                with self.subTest(what=what, root_was_quick=root_was_quick):
                    self.setUp()
                    body = self.bt.answer(self.begin())
                    with kill, self.assertRaises(Killed):
                        self.finish_directly(body)
                    self.assertEqual(len(self.inbox()), 1 if "note" in what else 0)      # whole, or not there
                    if root_was_quick:
                        self.runner()
                    run = self.ok(self.gate.call("finish", body))["run"]
                    self.assertLessEqual(len(self.inbox()), 1)
                    self.runner()
                    self.runner()
                    self.assertEqual([(x["run"], x["outcome"]) for x in self.lines()], [(run, "done")])
                    self.assertEqual(self.inbox("quarantine"), [])
        self.assertIs(os.link, real_link)

    def test_killed_while_issuing(self):
        with mock.patch.object(state.os, "replace", side_effect=Killed), self.assertRaises(Killed):
            with store.Store(self.folder, self.ctx.now).change() as doc:
                doc["begins"]["x"] = [1]
        self.assertEqual(self.gate.store.read()["begins"], {})
        self.begin()

    def test_a_state_file_that_does_not_read_back(self):
        """Set aside, never deleted; the gate goes on with an empty one, because root trusts none of it."""
        body = self.bt.answer(self.begin())
        path = self.folder / "state.json"
        good = json.loads(path.read_bytes())
        for bad in (b"", b"{", b"[]", b"{}", json.dumps(dict(good, begins={"x": ["y"]})).encode(),
                    json.dumps(dict(good, issued={"short": {}})).encode(), json.dumps(dict(good, extra=1)).encode()):
            with self.subTest(bad=bad[:20]):
                path.write_bytes(bad)
                self.refused("nonce", self.gate.call("finish", body))
                self.assertEqual((self.folder / "state.json.broken").read_bytes(), bad)
        self.assertIn("set aside", self.gate.said[0])
        self.assertTrue(self.approved())

    def test_a_link_or_folder_in_place_of_the_inbox(self):
        """The gate follows nothing: with the inbox replaced by a link it writes nowhere."""
        elsewhere = self.folder / "elsewhere"
        elsewhere.mkdir()
        os.rmdir(self.ctx.run / "inbox")
        os.symlink(elsewhere, self.ctx.run / "inbox")
        self.refused("failed", self.gate.call("finish", self.bt.answer(self.begin())))
        self.assertEqual(list(elsewhere.iterdir()), [])


class ResultTest(GateCase):
    def test_only_for_the_device_and_login_that_approved(self):
        run = self.approved()
        self.runner()
        for call, body in (("result", {"run": run}), ("reach", {"nonce": self.nonces[run]})):
            self.assertEqual(self.ok(self.gate.call(call, body))["state"], "done")
            self.refused("run", self.gate.call(call, body, X_Forwarded_For=PC_IP))
        for other in ("r" + "0" * 20, "", "../config", "u" + run[1:]):
            self.refused("run", self.gate.call("result", {"run": other}))
        for other in (canon.b64u_encode(os.urandom(32)), "", run, "../x"):
            self.refused("run", self.gate.call("reach", {"nonce": other}))

    def test_a_check_in_needs_the_nonce(self):
        """The run id is a file name everybody on the server can read; a program that gets past 5a knows no more."""
        run = self.approved(self.close_ports, "close-media-lan")
        self.runner()
        self.refused("body", self.gate.call("reach", {"run": run}))
        self.refused("run", self.gate.call("reach", {"nonce": run}))
        self.assertEqual(self.inbox(), [])
        public = [p for d in (self.ctx.run / "results", self.ctx.log) for p in d.iterdir()]
        self.assertTrue(public)
        for p in public:
            self.assertNotIn(self.nonces[run], p.read_text())

    def test_the_newest_waiting_run_is_found(self):
        """Two that wait, as after a start that died before it superseded the older one."""
        first = self.approved(self.close_ports, "close-media-lan")
        self.ctx.now.t += 5
        second = self.approved(self.close_ports, "close-media-lan")
        for run in (first, second):
            logs.write_result(self.ctx, run, action="close-media-lan", state="waiting")
        self.assertEqual(self.ok(self.gate.call("result"))["run"], second)

    def test_a_check_in_only_while_root_says_waiting(self):
        run = self.approved(self.close_ports, "close-media-lan")
        for state_word in (None, "running", "done", "undone"):
            if state_word:
                logs.write_result(self.ctx, run, state=state_word)
            self.ctx.now.t += 100
            for p in (self.ctx.run / "inbox").iterdir():
                p.unlink()
            self.ok(self.reach(run))
            self.assertEqual(self.inbox(), [], state_word)

    def test_a_run_is_remembered_a_day(self):
        run = self.approved()
        self.runner()
        t0 = self.ctx.now.t
        self.ctx.now.t = t0 + 86399
        self.begin()
        self.ok(self.gate.call("result", {"run": run}))
        self.ctx.now.t = t0 + 86400
        self.begin()
        self.refused("run", self.gate.call("result", {"run": run}))

    def test_before_root_answered(self):
        """Every key is there and null, so the page never has to guess; "Nothing ran" is only root's to say."""
        run = self.approved()
        res = self.ok(self.gate.call("result", {"run": run}))
        self.assertEqual(res, dict(dict.fromkeys(logs.RESULT_KEYS), run=run, steps=[]))
        self.assertEqual(self.ok(self.gate.call("result")), dict(dict.fromkeys(logs.RESULT_KEYS), steps=[]))

    def test_steps(self):
        run = self.approved()
        self.runner()
        (self.ctx.log / ("run-%s.log" % run)).write_bytes(
            b"ZEUS_STEP=1/2 Closing\r\nnoise ZEUS_STEP=9/9 no\nZEUS_STEP=x/2 no\nZEUS_STEP=2/2 " + b"\xff" * 300 + b"\n")
        steps = self.ok(self.gate.call("result", {"run": run}))["steps"]
        self.assertEqual((steps[0], steps[1][:2], len(steps[1][2])), ([1, 2, "Closing"], [2, 2], 200))
        self.assertEqual(len(steps), 2)

    def test_the_whole_reach_check(self):
        """The phone closes the ports, opens the page again, and checks in; root keeps the change."""
        run = self.approved(self.close_ports, "close-media-lan")
        self.runner()
        res = self.ok(self.gate.call("result"))                      # any opening of the page finds the waiting run
        self.assertEqual((res["run"], res["state"]), (run, "waiting"))
        self.assertIsNone(self.ok(self.gate.call("result", X_Forwarded_For=PC_IP))["run"])
        self.refused("run", self.reach(run, X_Forwarded_For=PC_IP))
        self.assertEqual(self.inbox(), [])
        self.assertEqual(self.ok(self.reach(run))["state"], "waiting")
        self.assertEqual(runner.parse_record((self.ctx.run / "inbox" / ("reach-" + run)).read_bytes())["type"], "reach")
        self.runner()
        self.assertEqual(self.ok(self.reach(run))["state"], "done")
        self.assertEqual(self.inbox(), [])                           # nothing waits any more: nothing written
        self.assertEqual(self.lines()[-1]["reach"], "kept")

    def test_a_check_in_every_30_seconds_at_most(self):
        """The page asks every second; root opens 50 entries an hour, so its other records must keep their places."""
        run = self.approved(self.close_ports, "close-media-lan")
        self.runner()
        t0, written = self.ctx.now.t, 0
        for i in range(0, 600, 10):
            self.ctx.now.t = t0 + i
            self.ok(self.reach(run))
            for name in self.inbox():
                (self.ctx.run / "inbox" / name).unlink()             # root found its lock busy each time
                written += 1
        self.assertEqual(written, 20)

    def test_after_a_restart_the_wait_is_still_found(self):
        run = self.approved(self.close_ports, "close-media-lan")
        self.runner()
        (self.ctx.run / "results" / (run + ".json")).unlink()        # /run is empty after a restart
        self.assertIsNone(self.ok(self.gate.call("result"))["run"])
        self.assertEqual(reach.boot(self.ctx), 0)
        self.gate.close()
        self.gate = self.server()
        self.assertEqual(self.ok(self.gate.call("result"))["run"], run)

    def test_a_result_that_does_not_read_back(self):
        run = self.approved()
        (self.ctx.run / "results" / (run + ".json")).write_bytes(b"{")
        self.refused("files", self.gate.call("result", {"run": run}))


class HistoryTest(GateCase):
    def test_review_failure_before_the_monthly_tail_is_still_unresolved(self):
        action = "close-media-lan"
        logs.append_run(self.ctx, {"run": "r" + "f" * 20, "action": action, "outcome": "done", "reach": "undo-failed"})
        self.assertEqual(self.ok(self.gate.call("history"))["unsolved"], [action])
        # Keep all records in the same month. Use real chained lines, without filling the filesystem.
        for i in range(1900):
            logs.append_run(self.ctx, {"run": "r%020x" % i, "action": "self-test", "outcome": "refused",
                                       "reason": "rate-limit", "class": "other",
                                       "seen": {"node": "phone", "login": "owner@example.com",
                                                "ip": PHONE_IP, "node_id": "nTEST1CNTRL"}})
        self.assertGreater(next(self.ctx.log.glob("runs-*.jsonl")).stat().st_size, 512 * 1024)
        answer = self.ok(self.gate.call("history"))
        self.assertEqual(answer["unsolved"], [action])
        self.assertEqual(sum(x["outcome"] == "refused" for x in answer["lines"]), 10)

    def test_review_inline_restoration_clears_an_older_failure(self):
        action = "close-media-lan"
        for i, restored in enumerate((False, True)):
            logs.append_run(self.ctx, {"run": "r%020x" % i, "action": action, "outcome": "failed",
                                       "undo_ran": True, "undo_ok": restored})
            self.assertEqual(self.ok(self.gate.call("history"))["unsolved"], [] if restored else [action])

    def test_review_failed_undo_with_only_a_result_is_visible(self):
        """A pending log write must not leave the page with an empty list of unresolved failures."""
        action = "close-media-lan"
        run = self.approved(self.close_ports, action)
        self.runner()
        self.ctx.now.t += 601
        failed = runner.ScriptOutcome(3, True, 0.1, False, True)
        with mock.patch.object(runner, "run_entry", return_value=failed), \
                mock.patch.object(logs, "_append", side_effect=OSError(28, "disk full")):
            try:
                reach.tick(self.ctx, run)
            except OSError as error:
                self.assertEqual(error.errno, 28)
        result = self.ok(self.gate.call("result", {"run": run}))
        self.assertEqual((result["state"], result["undo_ok"]), ("failed", False))
        self.assertEqual(self.ok(self.gate.call("history"))["unsolved"], [action])

    def test_refusals_do_not_push_a_run_out_of_sight(self):
        logs.append_run(self.ctx, {"run": "r" + "1" * 20, "action": "self-test", "outcome": "undone"})
        for i in range(30):
            logs.append_run(self.ctx, {"run": None, "outcome": "refused", "class": "garbage", "reason": "malformed"})
        lines = self.ok(self.gate.call("history"))["lines"]
        self.assertEqual([x["outcome"] for x in lines], ["undone"] + ["refused"] * 10)

    def test_an_undo_that_failed_is_told(self):
        for ok in (True, False, None):
            logs.append_run(self.ctx, dict({"run": "r" + "1" * 20, "action": "close-media-lan", "outcome": "failed"},
                                           **({} if ok is None else {"undo_ran": True, "undo_ok": ok})))
        self.assertEqual([x["undo"] for x in self.ok(self.gate.call("history"))["lines"]], [None, "failed", None])

    def test_a_change_that_could_not_be_put_back_stays_unsolved(self):
        def ran(action, **more):
            logs.append_run(self.ctx, dict({"run": "r" + "1" * 20, "action": action, "outcome": "done"}, **more))

        def unsolved():
            return self.ok(self.gate.call("history"))["unsolved"]
        self.assertEqual(unsolved(), [])
        for bad in ({"reach": "undo-failed"}, {"outcome": "failed", "undo_ran": True, "undo_ok": False}):
            ran("close-media-lan", **bad)
            for _ in range(12):
                ran("restart-bluetooth")
            ran("open-media-lan", outcome="stopped")
            ran("open-media-lan", outcome="refused")
            logs.append_run(self.ctx, {"run": "r" + "2" * 20, "outcome": "key-checked", "action": "check-key"})
            self.assertEqual(unsolved(), ["close-media-lan"])
            self.ctx.now.t += 40 * 86400                       # also in another month's file
            ran("restart-bluetooth")
            self.assertEqual(unsolved(), ["close-media-lan"])
            ran("open-media-lan", reach="kept")
            self.assertEqual(unsolved(), [])

    def test_ten_lines_without_ids(self):
        for i in range(12):
            self.ctx.now.t += 200
            logs.append_run(self.ctx, {"run": "r%020x" % i, "action": "self-test", "outcome": "done",
                                       "key": {"ref": "0" * 16, "label": "phone"},
                                       "assertion": {"signature": "SECRET"}, "seen": {"login": "owner@example.com"}})
        lines = self.ok(self.gate.call("history"))["lines"]
        self.assertEqual([x["run"] for x in lines], ["r%020x" % i for i in range(2, 12)])
        self.assertEqual(set(lines[0]), {"t", "run", "action", "title", "outcome", "reason", "reach", "undo", "label"})
        self.assertEqual((lines[0]["label"], lines[0]["outcome"]), ("phone", "done"))
        self.assertEqual(lines[0]["title"], config.load_actions(self.ctx)[0]["self-test"].title)
        self.assertNotIn("SECRET", json.dumps(lines))

    def test_across_months_and_odd_lines(self):
        (self.ctx.log / "runs-2026-10.jsonl").write_bytes(b'{"run":"old","outcome":"done"}\n')
        (self.ctx.log / "runs-2026-11.jsonl").write_bytes(b'not json\n[]\n{"run":["x"],"action":{"a":1},"key":7}\n')
        lines = self.ok(self.gate.call("history"))["lines"]
        self.assertEqual([x["run"] for x in lines], ["old", None, None, None])

    def test_a_very_long_log_is_read_from_its_end(self):
        with open(self.ctx.log / "runs-2026-11.jsonl", "wb") as f:
            for i in range(200):
                f.write(json.dumps({"run": "r%d" % i, "pad": "x" * 8000}).encode() + b"\n")
        lines = self.ok(self.gate.call("history"))["lines"]
        self.assertEqual([x["run"] for x in lines], ["r%d" % i for i in range(190, 200)])


class EnrolTest(GateCase):
    """The registration call. The commands that open the window and read the submissions are Z2c."""

    def setUp(self):
        super().setUp()
        self.sitting = canon.b64u_encode(os.urandom(32))
        self.window()

    def window(self, mode=0o640, **over):
        doc = dict({"sitting": self.sitting, "until": int(self.ctx.now()) + 600, "actions": [
            {"action": "self-test", "userId": "dXNlcg"}, {"action": "restart-bluetooth", "userId": "dXNlcjI"}]}, **over)
        path = self.ctx.run / calls.WINDOW_FILE
        if os.path.lexists(path):
            path.unlink()
        path.write_text(json.dumps(doc))
        os.chmod(path, mode)
        return path

    def submission(self, **over):
        key = {"action": "self-test", "credentialId": "AAAA", "publicKey": "AAAA", "alg": -7, "clientDataJSON": "AAAA",
               "authenticatorData": "AAAA"}
        return dict({"sitting": self.sitting, "code": "012345", "label": "phone",
                     "keys": [key, dict(key, action="restart-bluetooth", alg=-257)]}, **over)

    def test_ask_and_submit(self):
        asked = self.ok(self.gate.call("enrol"))
        self.assertEqual(asked, {"sitting": self.sitting, "until": int(self.ctx.now()) + 600, "rpId": "h.example",
                                 "algs": [-7, -257], "actions": [{"action": "self-test", "userId": "dXNlcg"},
                                                                 {"action": "restart-bluetooth", "userId": "dXNlcjI"}]})
        self.assertEqual(self.ok(self.gate.call("enrol", self.submission())), {"sent": True})
        (name,) = self.inbox("enrol")
        path = self.ctx.run / "enrol" / name
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o600)
        self.assertEqual(json.loads(path.read_bytes()), dict(self.submission(), type="enrol", seen={
            "login": "owner@example.com", "node": "phone", "node_id": "nTEST1CNTRL", "ip": PHONE_IP}))
        self.assertEqual(self.inbox(), [])                          # root's runner never hears of it

    def test_no_window(self):
        def link():
            path = self.window()
            os.rename(path, self.ctx.run / "real.json")
            os.symlink(self.ctx.run / "real.json", path)

        def fifo():
            path = self.window()
            path.unlink()
            os.mkfifo(path, 0o640)
        cases = {"none": lambda: self.window().unlink(), "over": lambda: self.window(until=int(self.ctx.now())),
                 "too long": lambda: self.window(until=int(self.ctx.now()) + 601), "a link": link, "a pipe": fifo,
                 "writable by its group": lambda: self.window(mode=0o660), "a bad sitting": lambda: self.window(sitting="x"),
                 "an extra key": lambda: self.window(code="012345"), "not JSON": lambda: self.window().write_text("{")}
        for what, make in cases.items():
            with self.subTest(what):
                make()
                for body in ({}, self.submission()):
                    self.refused("window", self.gate.call("enrol", body))
        self.window()
        self.refused("window", self.gate.call("enrol", self.submission(sitting=canon.b64u_encode(os.urandom(32)))))
        self.assertEqual(self.inbox("enrol"), [])

    def test_a_window_file_that_is_not_root_s(self):
        cfg = config.load_config(self.ctx)
        self.ctx.root_uid += 1
        self.assertIsNone(calls.Calls(self.ctx, self.gate.store, cfg).window())

    def test_the_first_sitting_needs_no_owner_but_a_device(self):
        config.save_owners(self.ctx, [])
        self.ok(self.gate.call("enrol", self.submission()))
        self.refused("owner", self.gate.call("begin", {"action": "self-test"}))
        self.refused("identity", self.gate.call("enrol", X_Forwarded_For=SERVER_IP))
        config.save_owners(self.ctx, ["guest@example.com"])
        self.refused("owner", self.gate.call("enrol", self.submission()))

    def test_five_tries_per_device_and_fifteen_in_all(self):
        """Also across the gate's idle exits; what a try holds does not matter, and asking is not a try."""
        devices = {"192.0.2.%d" % (40 + i): whois("nD%d" % i, "d%d" % i) for i in range(4)}
        tailnet(self.ctx, devices)
        for i, ip in enumerate(sorted(devices)):
            for n in range(5):
                answer = self.gate.call("enrol", self.submission(code="12345" if n % 2 else "012345"), X_Forwarded_For=ip)
                self.refused("tries", answer) if i == 3 else self.assertIn(answer[0], (200, 400))
            self.refused("tries", self.gate.call("enrol", self.submission(), X_Forwarded_For=ip))
            self.ok(self.gate.call("enrol", X_Forwarded_For=ip))
            self.gate.close()
            self.gate = self.server()
        self.assertEqual(len(self.inbox("enrol")), 9)
        self.sitting = canon.b64u_encode(os.urandom(32))            # a new window counts from the start
        self.window()
        self.ok(self.gate.call("enrol", self.submission(), X_Forwarded_For="192.0.2.40"))

    def test_submissions_that_are_not_clean(self):
        key = self.submission()["keys"][0]
        bad = [{"code": "12345"}, {"code": "1234567"}, {"code": "\u0661" * 6}, {"code": "12345\n"}, {"label": ""},
               {"label": "   "}, {"label": "x" * 41}, {"label": "a\nb"}, {"label": "a\x1b[2J"}, {"keys": []},
               {"keys": [key, key]}, {"keys": [dict(key, action="close-media-lan")]}, {"keys": [dict(key, alg=-8)]},
               {"keys": [dict(key, alg=True)]}, {"keys": [dict(key, extra=1)]}, {"keys": ["x"]},
               {"keys": [dict(key, publicKey="a+")]}]
        for over in bad:
            with self.subTest(over=str(over)[:60]):
                self.window(sitting=canon.b64u_encode(os.urandom(32)))
                sitting = self.ok(self.gate.call("enrol"))["sitting"]
                self.refused("body", self.gate.call("enrol", self.submission(sitting=sitting, **over)))
        self.assertEqual(self.inbox("enrol"), [])


class FloodTest(GateCase):
    def test_slow_requests_run_out_of_time(self):
        """One limit for the whole request, so a byte now and then keeps no place."""
        gate = self.server(read_s=0.5)
        for first in (b"", b"POST /history HTTP/1.1\r\n", "\r\n".join(
                ["POST /history HTTP/1.1"] + ["%s: %s" % kv for kv in gate.headers(b"x" * 50)]).encode() + b"\r\n\r\nx"):
            with self.subTest(first=first[:30]):
                t0 = time.monotonic()
                with gate.connect(5) as s:
                    s.sendall(first)
                    done = threading.Event()

                    def drip():
                        while not done.wait(0.1):
                            try:
                                s.sendall(b"x")
                            except OSError:
                                return
                    t = threading.Thread(target=drip)
                    t.start()
                    self.assertEqual(read_answer(s)[2], b"")
                    done.set()
                    t.join()
                self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(gate.gate.refused["gone"], 3)

    def hold(self, gate, n, **over):
        """n connections that sent a good head and never their body."""
        head = "\r\n".join(["POST /history HTTP/1.1"] + ["%s: %s" % kv for kv in gate.headers(b"{}", **over)])
        out = []
        for _ in range(n):
            s = gate.connect(5)
            self.addCleanup(s.close)
            s.sendall(head.encode() + b"\r\n\r\n")
            out.append(s)
        time.sleep(0.2)
        return out

    def test_one_device_cannot_take_every_place(self):
        gate = self.server(read_s=3)
        self.hold(gate, 4, X_Forwarded_For="192.0.2.30")
        self.refused("crowd", gate.call("history", X_Forwarded_For="192.0.2.30"))
        self.ok(gate.call("history"))

    def test_all_places_taken(self):
        gate = self.server(read_s=1.5, places=3)
        held = self.hold(gate, 3)
        status, headers, _ = gate.raw(b"")
        self.assertEqual(status, 503)
        [s.close() for s in held]
        time.sleep(0.2)
        self.ok(gate.call("history"))

    def test_strangers_take_no_place_and_do_not_keep_the_gate_awake(self):
        gate = self.server(idle_s=1, places=1)
        self.ctx.root_uid += 1
        end = time.monotonic() + 2.5
        statuses = set()
        while gate.thread.is_alive() and time.monotonic() < end:
            try:
                statuses.add(gate.raw(b"", timeout=0.3)[0])
            except OSError:
                break
        gate.thread.join(2)
        self.assertFalse(gate.thread.is_alive())
        self.assertIn(403, statuses)
        self.assertRegex(gate.said[-1], r"^refused since the start: peer \d+$")

    def test_too_many_calls_from_one_device(self):
        with mock.patch("zeus_root_gate.server.CALLS_MAX", 5):
            for _ in range(5):
                self.ok(self.gate.call("history"))
            self.refused("rate", self.gate.call("history"))
            self.ok(self.gate.call("history", X_Forwarded_For=PC_IP))

    def test_idle_exit(self):
        gate = self.server(idle_s=0.5)
        self.ok(gate.call("history"))
        gate.thread.join(5)
        self.assertFalse(gate.thread.is_alive())
        s = gate.connect(1)     # the socket is systemd's: it stays open
        s.close()

    def test_an_error_nobody_expected_says_nothing(self):
        with mock.patch.object(calls.Calls, "history", side_effect=ValueError("owner@example.com SECRET")):
            self.refused("failed", self.gate.call("history"))
        self.assertEqual(self.gate.said, ["a request failed: ValueError"])
        self.ok(self.gate.call("history"))


class QuietTest(GateCase):
    """What the gate keeps and what it says: no key id, no user handle, nothing from a request."""

    def test_no_key_id_outside_the_record_and_the_answer(self):
        run = self.approved(self.close_ports, "close-media-lan")
        self.gate.call("finish", {"nonce": "x"})
        self.gate.call("begin", {"action": "owner@example.com"}, Tailscale_User_Login="evil@example.com")
        self.runner()
        self.reach(run)
        self.runner()
        self.gate.close()
        key = self.close_ports.key
        ids = [canon.b64u_encode(key.id), canon.b64u_encode(key.user), key.id.hex(), key.user.hex()]
        places = [self.folder, self.ctx.log, self.ctx.run / "results", self.ctx.run / "quarantine"]
        text = "\n".join(p.read_bytes().decode("latin-1") for d in places for p in d.iterdir()) + "\n".join(self.gate.said)
        self.assertIn(key.ref, text)
        for secret in ids:
            self.assertNotIn(secret, text)
        self.assertEqual(len(self.gate.said), 1)
        self.assertRegex(self.gate.said[0], r"^refused since the start: [a-z0-9 ,-]+$")

    def test_it_writes_only_into_its_three_folders(self):
        """Every other folder can be read-only for it, as its unit makes them (skips the bits only root ignores)."""
        def listing():
            out = {}
            for top in (self.ctx.etc, self.ctx.log, self.ctx.lib, self.ctx.libexec, self.ctx.run):
                for d, _, names in os.walk(top):
                    for n in names:
                        st = os.lstat(os.path.join(d, n))
                        out[os.path.join(d, n)] = (st.st_mtime_ns, st.st_size, st.st_ino)
            return out
        before = listing()
        self.approved()
        self.gate.call("history")
        self.gate.call("result")
        new = {k for k, v in listing().items() if before.get(k) != v}
        self.assertEqual({os.path.dirname(p) for p in new}, {str(self.ctx.run / "inbox")})
        self.assertEqual([p.name for p in self.folder.iterdir()], ["state.json"])
        self.assertEqual(stat.S_IMODE(os.stat(self.folder / "state.json").st_mode), 0o600)

    def test_what_it_loads(self):
        """Never `zeus`, never `cryptography`; and zeus-root never loads the gate."""
        code = ("import sys; sys.path.insert(0, %r); import zeus_root_gate.__main__, zeus_root_gate.calls\n"
                "print(sorted(m for m in sys.modules if m.split('.')[0] in ('zeus', 'cryptography')))")
        out = subprocess.run([sys.executable, "-I", "-c", code % str(root_support.ROOT)], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "[]", out.stderr)
        for path in root_support.ROOT.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"^\s*(from|import) zeus(\.| )", text, re.M), path)
            if path.parent.name == "zeus_root":
                self.assertNotIn("zeus_root_gate", re.sub(r'""".*?"""', "", text, flags=re.S), path)

    def test_begin_and_finish_without_cryptography(self):
        """The whole normal path of the gate, in a process where importing `cryptography` fails."""
        began = self.begin()
        body = self.bt.answer(began)
        with mock.patch.dict(sys.modules, {"cryptography": None}):
            self.begin("close-media-lan")
            self.ok(self.gate.call("finish", body))


class MainTest(unittest.TestCase):
    """The start: only as its own account, only with systemd's socket, and a failure waits before it ends."""

    def setUp(self):
        need("linux")

    def test_the_socket_from_systemd(self):
        from zeus_root_gate.server import inherited_socket
        for env in ({}, {"LISTEN_PID": "1", "LISTEN_FDS": "1"}, {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "2"},
                    {"LISTEN_PID": str(os.getpid())}):
            with self.subTest(env=env), self.assertRaises(RuntimeError):
                inherited_socket(env)

    def test_only_the_socket_file(self):
        """A port, another file, a datagram socket or one that does not listen: the gate does not start on it."""
        code = ("import os,socket,sys; sys.path.insert(0, %r)\n"
                "from zeus_root_gate.server import inherited_socket\n"
                "kind, path = sys.argv[1:]\n"
                "s = socket.create_server(('127.0.0.1', 0)) if kind == 'port' else socket.socket(socket.AF_UNIX,"
                " socket.SOCK_DGRAM if kind == 'datagram' else socket.SOCK_STREAM)\n"
                "if kind != 'port': s.bind(path + ('x' if kind == 'elsewhere' else ''))\n"
                "if kind in ('good', 'elsewhere'): s.listen()\n"
                "os.dup2(s.fileno(), 3)\n"
                "try: inherited_socket({'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '1'}, path); print('ok')\n"
                "except RuntimeError: print('refused')\n") % str(root_support.ROOT)
        for kind in ("good", "port", "elsewhere", "datagram", "not listening"):
            with self.subTest(kind), tempfile.TemporaryDirectory() as tmp:
                out = subprocess.run([sys.executable, "-I", "-c", code, kind, tmp + "/s"], capture_output=True, text=True)
                self.assertEqual(out.stdout.strip(), "ok" if kind == "good" else "refused", out.stderr)

    def test_a_start_that_cannot_work_waits(self):
        from zeus_root_gate import __main__ as main
        kept = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(kept)))
        mask = os.umask(0o022)
        self.addCleanup(os.umask, mask)
        with mock.patch.object(main.time, "sleep") as sleep, mock.patch.object(main.sys, "stderr"):
            with mock.patch.object(main.Ctx, "system", side_effect=RuntimeError("not installed")):
                self.assertEqual(main.main(), 1)
            other = mock.Mock(gate_uid=os.geteuid() + 1, gate_gid=os.getegid())
            with mock.patch.object(main.Ctx, "system", return_value=other):
                self.assertEqual(main.main(), 1)
        self.assertEqual(sleep.call_args_list, [mock.call(5)] * 2)


if __name__ == "__main__":
    unittest.main()
