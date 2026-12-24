"""root/units/: every line that matters, read from the files (design §16.3 and §16.4, contract §8).

The settings are compared whole, so a line that is dropped, weakened or added shows. tests/units/run.sh runs the same
files under a real systemd (it needs root). Here systemd's own tools check them where they exist.
"""
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.root_support import ROOT, need
from zeus_root import config, ctx, reach, runner, serve
from zeus_root_gate import server, store

UNITS = ROOT / "units"
RUNNER = "/usr/bin/python3 -I /usr/local/libexec/zeus-root/zeus-root "
SANDBOX = {"Type": "oneshot", "NoNewPrivileges": "yes", "PrivateNetwork": "yes", "PrivateTmp": "yes",
           "ProtectHome": "yes", "ProtectSystem": "true",
           "ReadWritePaths": "-/var/lib/zeus-root -/var/log/zeus-root -/run/zeus-root", "UMask": "0022",
           "KillMode": "control-group", "KillSignal": "SIGKILL", "TimeoutStartSec": "900"}
WAITING_PAIRS = 3              # the put-backs one start is given time for (root/README.md: what Z5 must check)


def read(name):
    """{section: {key: value}}; a key that appears twice fails, so nothing hides behind a later line."""
    out, section = {}, None
    for line in (UNITS / name).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            section = out.setdefault(line.strip("[]"), {})
            continue
        key, _, value = line.partition("=")
        if key in section:
            raise AssertionError("%s: %s twice" % (name, key))
        section[key] = value
    return out


class UnitTest(unittest.TestCase):
    def test_the_files(self):
        self.assertEqual(sorted(p.name for p in UNITS.iterdir()), sorted([
            "zeus-root-gate.socket", "zeus-root-gate.service", "zeus-root-run.path", "zeus-root-run.service",
            "zeus-root-reach@.timer", "zeus-root-reach@.service", "zeus-root-boot.service", "zeus-root-gate.sysusers.conf",
            "zeus-root.tmpfiles.conf"]))
        for p in UNITS.iterdir():
            self.assertNotIn("\\", p.read_text(encoding="utf-8"), "a line that goes on hides from this test")

    def test_the_socket(self):
        u = read("zeus-root-gate.socket")
        self.assertEqual(u["Socket"], {"ListenStream": ctx.GATE_SOCKET, "SocketUser": "root", "SocketGroup": "root",
                                       "SocketMode": "0600", "DirectoryMode": "0755", "Accept": "no",
                                       "TriggerLimitIntervalSec": "0"})
        self.assertEqual(self.folders()[os.path.dirname(ctx.GATE_SOCKET)], (0o755, "root", "root"))
        self.assertNotIn(":", ctx.GATE_SOCKET)       # tailscaled dials "unix" with an "address:port" as its path
        self.assertEqual(u["Install"], {"WantedBy": "sockets.target"})

    def test_the_gate(self):
        u = read("zeus-root-gate.service")
        self.assertEqual(u["Service"], {
            "Type": "exec", "ExecStart": "/usr/bin/python3 -I /usr/local/libexec/zeus-root-gate/zeus-root-gate",
            "User": ctx.GATE_ACCOUNT, "Group": ctx.GATE_ACCOUNT, "UMask": "0077", "NoNewPrivileges": "yes",
            "CapabilityBoundingSet": "", "AmbientCapabilities": "", "ProtectSystem": "strict", "ProtectHome": "yes",
            "PrivateTmp": "yes", "PrivateDevices": "yes", "InaccessiblePaths": "/dev/shm", "ReadOnlyPaths": "/run",
            "StateDirectory": ctx.GATE_ACCOUNT, "StateDirectoryMode": "0700",
            "ReadWritePaths": "/run/zeus-root/inbox /run/zeus-root/enrol",
            "IPAddressDeny": "any", "RestrictAddressFamilies": "AF_UNIX", "ProtectKernelTunables": "yes",
            "ProtectKernelModules": "yes", "ProtectKernelLogs": "yes", "ProtectControlGroups": "yes",
            "ProtectClock": "yes", "ProtectHostname": "yes", "RestrictNamespaces": "yes", "RestrictRealtime": "yes",
            "RestrictSUIDSGID": "yes", "LockPersonality": "yes", "SystemCallArchitectures": "native",
            "SystemCallFilter": "@system-service", "LimitFSIZE": "1M", "LimitCORE": "0", "MemoryMax": "64M", "MemorySwapMax": "0",
            "TasksMax": "64", "KillMode": "control-group", "TimeoutStopSec": "10"})
        self.assertEqual({k: u["Unit"][k] for k in ("Requires", "After", "StartLimitIntervalSec")},
                         {"Requires": "zeus-root-gate.socket", "After": "zeus-root-gate.socket", "StartLimitIntervalSec": "0"})
        self.assertNotIn("Install", u)                          # only its socket starts it

    def test_the_gate_s_state_fits_its_file_limit(self):
        """state.json stays well under LimitFSIZE=1M with every place taken."""
        from zeus_root import canon
        x = {"action": "a" * 40, "params": {"key": "0" * 16}, "list": "0" * 64, "exp": 1794000000, "login": "l" * 64,
             "node_id": "n" * 32, "offered": ["0" * 16] * 4, "run": "r" + "0" * 20, "at": 1794000000.123456, "reach": None}
        doc = {"%043d" % i: x for i in range(store.ISSUED_MAX)}
        self.assertLess(len(canon.canonical(doc)), 1 << 19)
        self.assertGreater(64, server.PLACES * 2)               # TasksMax: its threads and tailscale's

    def test_the_path(self):
        u = read("zeus-root-run.path")
        self.assertEqual(u["Path"], {"DirectoryNotEmpty": "/run/zeus-root/inbox", "Unit": "zeus-root-run.service"})
        self.assertEqual(u["Install"], {"WantedBy": "paths.target"})

    def test_the_three_services_of_root_share_one_sandbox(self):
        for name, args in (("run", "run"), ("reach@", "reach-tick %i"), ("boot", "boot")):
            with self.subTest(name):
                self.assertEqual(read("zeus-root-%s.service" % name)["Service"], dict(SANDBOX, ExecStart=RUNNER + args))

    def test_no_start_limit_where_a_limit_would_stop_every_root_action(self):
        for name in ("run", "reach@"):
            self.assertEqual(read("zeus-root-%s.service" % name)["Unit"]["StartLimitIntervalSec"], "0")
        for name in ("run", "reach@"):
            self.assertNotIn("Install", read("zeus-root-%s.service" % name))
        self.assertEqual(ctx.FAIL_PAUSE_S, 10)                  # what stands in for the limit

    def test_the_boot_service(self):
        u = read("zeus-root-boot.service")
        self.assertEqual((u["Unit"]["After"], u["Install"]), ("firewalld.service", {"WantedBy": "multi-user.target"}))

    def test_the_timer(self):
        u = read("zeus-root-reach@.timer")
        self.assertEqual(u["Timer"], {"OnActiveSec": "1min", "OnUnitActiveSec": "1min", "AccuracySec": "10s"})
        self.assertNotIn("Install", u)
        self.assertEqual(reach.TIMER % "r0", "zeus-root-reach@" + "r0.timer")

    def test_the_time_limit_is_the_sum_of_what_a_start_waits_for(self):
        """Design §16.4 step 6: the lock, Serve's four reads, a script and its undo, the timers around them, and before
        that one undo for each pair that waits. A limit that is too short would kill a put-back halfway."""
        d = {f.name: f.default for f in ctx.Ctx.__dataclass_fields__.values()}
        one_start = (d["lock_wait_s"] + 4 * serve.TIMEOUT_S + d["script_limit_s"] + d["undo_limit_s"]
                     + 3 * reach.TIMER_TIMEOUT_S)
        a_put_back = d["undo_limit_s"] + reach.TIMER_TIMEOUT_S
        total = one_start + WAITING_PAIRS * a_put_back
        self.assertEqual((one_start, total), (420, 870))
        self.assertLessEqual(total, int(SANDBOX["TimeoutStartSec"]))

    def test_the_account(self):
        lines = [x for x in (UNITS / "zeus-root-gate.sysusers.conf").read_text().splitlines() if x and x[0] != "#"]
        self.assertEqual(lines, ['u zeus-root-gate - "Zeus root gate" - /usr/sbin/nologin'])

    def folders(self):
        out = {}
        for line in (UNITS / "zeus-root.tmpfiles.conf").read_text().splitlines():
            if line and line[0] != "#":
                kind, path, mode, user, group, age = line.split()
                self.assertEqual((kind, age), ("d", "-"))           # made, never emptied and never aged out
                self.assertNotIn(path, out)
                out[path] = (int(mode, 8), user, group)
        return out

    def test_the_folders_are_the_ones_root_checks(self):
        """The same owners and modes as the file rules root applies before every run (config._rules)."""
        c = ctx.Ctx(etc=Path("/etc/zeus-root"), run=Path("/run/zeus-root"), lib=Path("/var/lib/zeus-root"),
                    log=Path("/var/log/zeus-root"), libexec=Path("/x"), proc=Path("/proc"), root_uid=0, gate_uid=7,
                    gate_gid=7, now=None, tz=None, cmd=None, ask=None)
        got = self.folders()
        names = {0: "root", 7: "zeus-root-gate"}
        for path, folder, uid, gid, mode, _ in config._rules(c):
            if folder and not str(path).startswith(("/etc", "/x")):
                self.assertIn(str(path), got)
                have = got[str(path)]
                self.assertEqual((have[1], have[2]), (names[uid], names[gid or 0]), path)
                self.assertEqual(have[0], 0o755 if mode is None else mode, path)
        self.assertEqual(got["/var/lib/zeus-root/nonces"], (0o700, "root", "root"))
        self.assertEqual(got["/var/lib/zeus-root/reach"], (0o700, "root", "root"))
        self.assertEqual(len(got), 10)

    def test_the_runner_paths(self):
        self.assertEqual(runner.OPEN_PER_HOUR, 50)              # the gate's own limits stay below it
        self.assertLessEqual(3600 // store.REACH_AGAIN_S // 6, 20)
        self.assertEqual(RUNNER.split()[0], "/usr/bin/python3")


class ToolsTest(unittest.TestCase):
    """systemd's own tools on the same files, where they are installed."""

    def tool(self, name):
        need("linux")
        path = shutil.which(name)
        if path is None:
            self.skipTest(name + " is not installed")
        return path

    def test_systemd_reads_every_unit(self):
        tool = self.tool("systemd-analyze")
        with tempfile.TemporaryDirectory() as tmp:
            names = []
            for p in UNITS.iterdir():
                if p.suffix != ".conf":
                    (Path(tmp) / p.name).write_text(p.read_text())
                    names.append(p.name.replace("@.", "@r%s." % ("0" * 20)))
            r = subprocess.run([tool, "verify", "--man=no", *names], capture_output=True, text=True, cwd=tmp,
                               env=dict(os.environ, SYSTEMD_UNIT_PATH=tmp + ":"))
        ours = [x for x in r.stderr.splitlines() if "zeus-root" in x]
        self.assertEqual((r.returncode, ours), (0, []), r.stderr)

    def test_tmpfiles_and_sysusers_in_a_folder(self):
        """The real tools make the account and the folders under a scratch root (owners only when run by root)."""
        users, files = self.tool("systemd-sysusers"), self.tool("systemd-tmpfiles")
        if os.geteuid() != 0:
            self.skipTest("needs root to give folders to another account")
        with tempfile.TemporaryDirectory() as tmp:
            for d in ("etc", "run", "var/lib", "var/log"):
                (Path(tmp) / d).mkdir(parents=True)
            subprocess.run([users, "--root", tmp, str(UNITS / "zeus-root-gate.sysusers.conf")], check=True, capture_output=True)
            passwd = (Path(tmp) / "etc/passwd").read_text()
            m = re.search(r"^zeus-root-gate:[^:]*:(\d+):(\d+):Zeus root gate:/:/usr/sbin/nologin$", passwd, re.M)
            self.assertIsNotNone(m, passwd)
            for _ in range(2):                                 # and again at the next boot
                subprocess.run([files, "--create", "--root", tmp, str(UNITS / "zeus-root.tmpfiles.conf")], check=True,
                               capture_output=True)
            for path, (mode, user, group) in UnitTest.folders(self).items():
                st = os.lstat(tmp + path)
                self.assertTrue(stat.S_ISDIR(st.st_mode), path)
                self.assertEqual((stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid),
                                 (mode, 0 if user == "root" else int(m[1]), 0 if group == "root" else int(m[2])), path)


class BuildTest(unittest.TestCase):
    def test_the_two_programs(self):
        """scripts/build-root.sh: zeus-root holds no gate, the gate holds the checks it shares, neither holds zeus."""
        need("linux")
        import zipfile
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["bash", str(ROOT.parent / "scripts/build-root.sh"), tmp], check=True, capture_output=True)
            tops = {n: {x.split("/")[0] for x in zipfile.ZipFile(Path(tmp) / n).namelist()}
                    for n in ("zeus-root", "zeus-root-gate")}
            self.assertEqual(tops, {"zeus-root": {"__main__.py", "zeus_root"},
                                    "zeus-root-gate": {"__main__.py", "zeus_root", "zeus_root_gate"}})
            import sys
            from zeus_root import __version__
            for n in tops:
                self.assertEqual((Path(tmp) / n).read_bytes().split(b"\n")[0], b"#!/usr/bin/python3 -I")
                self.assertEqual(stat.S_IMODE(os.stat(Path(tmp) / n).st_mode), 0o755)
            r = subprocess.run([sys.executable, "-I", tmp + "/zeus-root", "version"], capture_output=True, text=True, cwd="/")
            self.assertEqual((r.returncode, r.stdout), (0, __version__ + "\n"))


if __name__ == "__main__":
    unittest.main()
