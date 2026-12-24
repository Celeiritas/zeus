"""The checks of tests/units/run.sh: `prepare <root>` fills the throwaway system, `run` is a unit inside it.

This program plays Tailscale Serve (a root process that connects to the gate) and, through setpriv, the normal user.
"""
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
UNITS = REPO / "root" / "units"
GATE, PHONE, OTHER = "/run/zeus-root/gate.sock", "192.0.2.9", "192.0.2.20"
LIBEXEC, GATE_DIR = "/usr/local/libexec/zeus-root", "/usr/local/libexec/zeus-root-gate"
sys.path[:0] = [str(REPO), str(REPO / "root")]

SCRIPTS = {"restart-bluetooth": "echo ZEUS_STEP=1/1 Restarting\necho ZEUS_STAGE=change\n/usr/bin/systemctl is-active -q tailscaled",
           "close-media-lan": "echo ZEUS_STAGE=change\necho closed > /etc/ports\n[ ! -e /etc/slow ] || sleep 60\n"
                              "[ ! -e /etc/stubborn ] || { trap '' TERM; touch /etc/started; sleep 6; echo closed > /etc/ports; }",
           "open-media-lan": "echo ZEUS_STAGE=change\necho open > /etc/ports"}


def sh(*argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, **kw)


# --- outside: the files of an install, as Z5 will place them ---------------------------------------------------------

def prepare(root):
    root = Path(root)
    os.environ["PYTHON"] = "/usr/bin/python3"
    out = root / "tmp" / "built"
    subprocess.run(["bash", str(REPO / "scripts/build-root.sh"), str(out)], check=True)
    for name, folder in (("zeus-root", LIBEXEC), ("zeus-root-gate", GATE_DIR)):
        d = root / folder[1:]
        d.mkdir(parents=True)
        (d / name).write_bytes((out / name).read_bytes())
        os.chmod(d / name, 0o755)
    units = root / "etc/systemd/system"
    for p in UNITS.iterdir():
        text = p.read_text()
        if p.name == "zeus-root-gate.sysusers.conf":
            (root / "etc/sysusers.d/zeus-root-gate.conf").write_text(text)
        elif p.name == "zeus-root.tmpfiles.conf":
            (root / "etc/tmpfiles.d/zeus-root.conf").write_text(text)
        else:
            (units / p.name).write_text(text)
    # the heartbeat faster than once a minute, so the checks need no minutes
    (units / "zeus-root-reach@.timer.d").mkdir()
    (units / "zeus-root-reach@.timer.d/fast.conf").write_text(
        "[Timer]\nOnActiveSec=\nOnUnitActiveSec=\nOnActiveSec=2s\nOnUnitActiveSec=2s\nAccuracySec=100ms\n")
    gate = (UNITS / "zeus-root-gate.service").read_text()         # the gate's sandbox around a program of ours
    (units / "probe.service").write_text(re.sub(r"Requires=.*\nAfter=.*\n", "", re.sub(
        "ExecStart=.*", "ExecStart=/usr/bin/python3 -I /repo/tests/units/checks.py probe", gate)))
    (units / "tailscaled.service").write_text("[Service]\nExecStart=/usr/bin/tailscaled infinity\n")
    (units / "checks.service").write_text(
        "[Unit]\nAfter=multi-user.target zeus-root-boot.service tailscaled.service zeus-root-run.path\n"
        "[Service]\nType=oneshot\nEnvironment=PYTHONDONTWRITEBYTECODE=1\nTimeoutStartSec=400\n"
        "ExecStart=/usr/bin/python3 /repo/tests/units/checks.py run\n"
        "ExecStopPost=/bin/sh -c '[ -e /out/done ] || { journalctl --no-pager -n 40 -o cat >> /out/log; echo 1 > /out/done; }'\n")
    (root / "usr/bin/tailscaled").write_bytes(Path("/usr/bin/sleep").read_bytes())
    os.chmod(root / "usr/bin/tailscaled", 0o755)
    os.symlink("/dev/null", units / "polkit.service")              # nobody to ask here, as on a server without a rule
    fake = root / "usr/share/tailnet"
    fake.mkdir()
    (root / "usr/bin/tailscale").write_text(
        "#!/bin/sh\ncase \"$*\" in\nip) echo 192.0.2.1;;\n'whois --json '*) exec cat \"/usr/share/tailnet/$3\";;\n"
        "'serve status --json') exec cat /usr/share/tailnet/serve;;\n'debug prefs') echo '{\"OperatorUser\":\"\"}';;\n"
        "*) exit 1;;\nesac\n")
    os.chmod(root / "usr/bin/tailscale", 0o755)


# --- inside ----------------------------------------------------------------------------------------------------------

def install():
    """Root's own files, with the helpers of the unit tests on the real paths."""
    from tests import root_support as rs
    from zeus_root import config
    from zeus_root.ctx import Ctx
    ctx = Ctx.system()
    actions = Path(LIBEXEC) / "actions"
    actions.mkdir()
    cfg = rs.install_config(ctx)
    doc = json.loads((rs.FIXTURES / "actions.json").read_text())
    import hashlib
    for e in doc["actions"]:
        body = ("#!/bin/sh\n" + SCRIPTS.get(e["id"], "exit 0") + "\n").encode()
        (actions / e["script"]).write_bytes(body)
        os.chmod(actions / e["script"], 0o755)
        e.update(sha256=hashlib.sha256(body).hexdigest(), min_gap_s=0, max_per_day=100)
    (ctx.etc / "actions.json").write_text(json.dumps(doc))
    config.save_keys(ctx, {})
    config.save_owners(ctx, ["owner@example.com"])
    for name in ("config.json", "actions.json"):
        os.chmod(ctx.etc / name, 0o644)
    fake = Path("/usr/share/tailnet")
    (fake / PHONE).write_text(rs.whois())
    (fake / OTHER).write_text(rs.whois("nPC2CNTRL", "pc"))
    (fake / "serve").write_text(json.dumps(rs.serve_status(cfg)))
    return ctx, {a: rs.Phone(ctx, action=a) for a in ("restart-bluetooth", "close-media-lan")}


def connect(timeout=20):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    s.connect(GATE)
    return s


def call(name, body, ip=PHONE):
    data = json.dumps(body).encode()
    head = ["POST /%s HTTP/1.1" % name, "Origin: https://h.example:4443", "Content-Type: application/json",
            "Content-Length: %d" % len(data), "X-Forwarded-For: " + ip, "Tailscale-User-Login: owner@example.com"]
    from tests.root_support import read_answer
    with connect() as s:
        s.sendall("\r\n".join(head).encode() + b"\r\n\r\n" + data)
        status, _, out = read_answer(s)
    return status, json.loads(out) if out else None


def as_user(*argv):
    return sh("setpriv", "--reuid=1000", "--regid=1000", "--clear-groups", *argv, cwd="/")


def until(what, seconds=12):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = what()
        if got:
            return got
        time.sleep(0.1)
    return what()


def show(unit, *props):
    out = sh("systemctl", "show", unit, *["-p" + p for p in props]).stdout
    return dict(x.split("=", 1) for x in out.splitlines())


def approve(phones, action):
    status, began = call("begin", {"action": action})
    assert status == 200, began
    status, done = call("finish", phones[action].answer(began))
    assert status == 200, done
    NONCES[done["run"]] = began["nonce"]
    return done["run"]


NONCES = {}


def state_of(run):
    p = Path("/run/zeus-root/results/%s.json" % run)
    return json.loads(p.read_text())["state"] if p.exists() else None


def watch():
    return show("zeus-root-run.path", "ActiveState")["ActiveState"]


class Checks:
    def __init__(self):
        self.out, self.bad = open("/out/log", "w", buffering=1), 0

    def that(self, what, ok, more=""):
        self.bad += not ok
        self.out.write(("ok    " if ok else "FAIL  ") + what + ("" if ok else "   " + str(more)) + "\n")

    def section(self, f, *args):
        self.out.write("-- " + f.__doc__.strip().split("\n")[0] + "\n")
        try:
            return f(self, *args)
        except Exception as e:
            import traceback
            self.that("no error", False, "%s: %s\n%s" % (type(e).__name__, e, traceback.format_exc()))


def folders(c):
    """sysusers and tmpfiles at this system's own boot"""
    entry = [x for x in Path("/etc/passwd").read_text().splitlines() if x.startswith("zeus-root-gate:")]
    c.that("the account is there, without a login", entry and entry[0].endswith(":/:/usr/sbin/nologin"), entry)
    import pwd
    gate = pwd.getpwnam("zeus-root-gate").pw_uid
    c.that("and is a system account", 0 < gate < 1000, gate)
    for path, uid, mode in (("/run/zeus-root", 0, 0o755), ("/run/zeus-root/inbox", 0, 0o770),
                            ("/run/zeus-root/enrol", 0, 0o770), ("/run/zeus-root/work", 0, 0o700),
                            ("/run/zeus-root/quarantine", 0, 0o700), ("/run/zeus-root/results", 0, 0o755),
                            ("/var/lib/zeus-root", 0, 0o700), ("/var/lib/zeus-root/nonces", 0, 0o700),
                            ("/var/lib/zeus-root/reach", 0, 0o700), ("/var/log/zeus-root", 0, 0o755)):
        st = os.lstat(path)
        c.that(path, (st.st_uid, stat.S_IMODE(st.st_mode)) == (uid, mode), (st.st_uid, oct(st.st_mode)))
    c.that("the boot service ran and ended well (no install yet: it says so)",
           show("zeus-root-boot.service", "ExecMainStatus")["ExecMainStatus"] == "1")


def sleeping(c):
    """nothing runs before the first request"""
    c.that("the socket listens", show("zeus-root-gate.socket", "SubState")["SubState"] == "listening")
    c.that("the gate does not run", show("zeus-root-gate.service", "ActiveState")["ActiveState"] == "inactive")
    c.that("the inbox is watched", watch() == "active")


def user(c):
    """the normal user"""
    st = os.lstat(GATE)
    c.that("the gate's socket is root's alone", stat.S_ISSOCK(st.st_mode) and
           (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (0, 0, 0o600), oct(st.st_mode))
    code = "import socket,sys;s=socket.socket(socket.AF_UNIX);s.%s(sys.argv[1]);print(s.recv(99).split()[1].decode())"
    r = as_user("python3", "-I", "-c", code % "connect", GATE)
    c.that("cannot connect to it", "Permission denied" in r.stderr, r)
    c.that("cannot rename or remove it", as_user("mv", GATE, GATE + "x").returncode and as_user("rm", "-f", GATE).returncode)
    c.that("cannot rename its folder", as_user("mv", "/run/zeus-root", "/run/x").returncode)
    os.chmod(GATE, 0o666)
    r = as_user("python3", "-I", "-c", code % "connect", GATE)
    c.that("is refused by the gate even if the file were open to all", r.stdout.strip() == "403", r)
    os.chmod(GATE, 0o600)
    sh("systemctl", "stop", "zeus-root-gate.socket", "zeus-root-gate.service")
    c.that("cannot take its place while the gate's socket is stopped",
           "Permission denied" in as_user("python3", "-I", "-c", code % "connect", GATE).stderr and
           "Error" in as_user("python3", "-I", "-c", code % "bind", GATE).stderr and
           as_user("rm", "-f", GATE).returncode)
    sh("systemctl", "start", "zeus-root-gate.socket")
    c.that("and it is root's alone again", stat.S_IMODE(os.lstat(GATE).st_mode) == 0o600 and tried("history"))
    for path in ("/etc/zeus-root/keys.json", "/etc/zeus-root/owners.json", "/run/zeus-root/inbox", "/run/zeus-root/work",
                 "/run/zeus-root/enrol", "/run/zeus-root/quarantine", "/var/lib/zeus-root", "/var/lib/zeus-root-gate"):
        r = as_user("sh", "-c", "ls %s/ || cat %s" % (path, path))
        c.that("cannot read " + path, r.returncode != 0 and not r.stdout, r)
    for path in ("/etc/zeus-root", "/run/zeus-root", "/run/zeus-root/results", "/var/log/zeus-root", LIBEXEC, GATE_DIR,
                 LIBEXEC + "/actions"):
        c.that("cannot write to " + path, as_user("touch", path + "/x").returncode != 0)
    r = as_user("systemctl", "start", "zeus-root-run.service")
    c.that("cannot start root's runner", r.returncode != 0, r)


def sandbox(c):
    """the gate's sandbox, around a program that tries everything"""
    r = sh("systemctl", "start", "probe.service")
    report = Path("/var/lib/zeus-root-gate/probe.json")
    until(report.exists)
    time.sleep(0.3)
    got = json.loads(report.read_text()) if report.exists() else {}
    report.unlink(missing_ok=True)
    for what, ok in sorted(got.items()):
        c.that(what, ok)
    c.that("the program ran to its end", "end" in got, (r, show("probe.service", "Result", "ExecMainStatus")))


def probe():
    """Runs as the gate, in the gate's sandbox. True means: as it should be."""
    got = {}

    def denied(what, f):
        try:
            f()
            got["cannot " + what] = False
        except (OSError, subprocess.SubprocessError):
            got["cannot " + what] = True
    status = dict(x.split(":\t", 1) for x in Path("/proc/self/status").read_text().splitlines() if ":\t" in x)
    got["is not root"] = os.getuid() != 0 and os.getgid() != 0
    got["has no capability, now or later"] = all(int(status[k], 16) == 0 for k in ("CapPrm", "CapEff", "CapBnd", "CapAmb"))
    got["gains no rights and is filtered"] = (status["NoNewPrivs"], status["Seccomp"]) == ("1", "2")
    for folder in ("/", "/etc", "/etc/zeus-root", "/usr/local/libexec/zeus-root", "/usr/local/libexec/zeus-root-gate",
                   "/run", "/run/zeus-root", "/run/zeus-root/work", "/run/zeus-root/results", "/run/zeus-root/quarantine",
                   "/var/lib", "/var/lib/zeus-root", "/var/log/zeus-root", "/home", "/root", "/sys/fs/cgroup", "/dev/shm"):
        denied("write to " + folder, lambda: Path(folder, "x").write_text("x"))
    for folder in ("/run/zeus-root/inbox", "/run/zeus-root/enrol", "/var/lib/zeus-root-gate"):
        try:
            Path(folder, ".probe").write_text("x")
            os.unlink(Path(folder, ".probe"))
            got["can write to " + folder] = True
        except OSError:
            got["can write to " + folder] = False
    for folder in ("/", "/run", "/run/zeus-root", "/run/zeus-root/results", "/var/lib/zeus-root"):
        try:
            got["%s is read-only, whoever asks" % folder] = bool(os.statvfs(folder).f_flag & os.ST_RDONLY)
        except PermissionError:
            got["%s cannot even be looked at" % folder] = True
    denied("see a home", lambda: os.listdir("/home/user"))
    denied("open an internet socket", lambda: socket.socket(socket.AF_INET))
    denied("open a packet socket", lambda: socket.socket(socket.AF_PACKET, socket.SOCK_RAW))
    denied("make a namespace", lambda: subprocess.run(["unshare", "-U", "true"], check=True, capture_output=True))
    denied("make a set-user-id file", lambda: os.chmod("/var/lib/zeus-root-gate", 0o4700))

    def big():
        import signal
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        with open("/var/lib/zeus-root-gate/big", "wb") as f:
            f.write(b"x" * (1 << 20) + b"y")
    denied("write a file over 1 MB", big)
    denied("change the mode of its inbox", lambda: os.chmod("/run/zeus-root/inbox", 0o755))
    Path("/var/lib/zeus-root-gate/big").unlink(missing_ok=True)
    got["sees every process and the addresses"] = Path("/proc/1/cmdline").exists() and "127.0.0.1" in Path("/proc/net/fib_trie").read_text()
    got["can ask tailscale"] = sh("/usr/bin/tailscale", "ip").stdout == "192.0.2.1\n"
    got["end"] = True
    p = Path("/var/lib/zeus-root-gate/probe.json")
    p.with_suffix(".new").write_text(json.dumps(got))
    os.replace(p.with_suffix(".new"), p)


def normal(c, phones):
    """the normal path: begin, finish, the runner, the result"""
    run = approve(phones, "restart-bluetooth")
    until(lambda: state_of(run) in ("done", "refused", "failed", "stopped"))
    status, res = call("result", {"run": run})
    c.that("the path unit started the runner and the script ran", (status, res["state"]) == (200, "done"), res)
    c.that("with its steps", res["steps"] == [[1, 1, "Restarting"]], res)
    c.that("the inbox is empty and still watched", not os.listdir("/run/zeus-root/inbox") and watch() == "active")
    c.that("the runner's unit is at rest", show("zeus-root-run.service", "Result")["Result"] == "success")
    c.that("the gate answered as its own account", show("zeus-root-gate.service", "ActiveState")["ActiveState"] == "active")
    status, h = call("history", {})
    c.that("history shows it", h["lines"][-1]["outcome"] == "done", h)


def timer_of(run):
    return show("zeus-root-reach@%s.timer" % run, "ActiveState")["ActiveState"]


def waits(c, phones):
    """the reach check with real timers"""
    run = approve(phones, "close-media-lan")
    until(lambda: state_of(run) == "waiting")
    c.that("a change that can cut the phone off waits", state_of(run) == "waiting", state_of(run))
    c.that("its timer runs", timer_of(run) == "active")
    c.that("the script could change /etc", Path("/etc/ports").read_text() == "closed\n")
    c.that("the phone finds it", call("result", {})[1]["run"] == run)
    c.that("another device does not", call("reach", {"nonce": NONCES[run]}, ip=OTHER)[0] == 404)
    call("reach", {"nonce": NONCES[run]})
    until(lambda: state_of(run) == "done")
    c.that("a check-in keeps it", state_of(run) == "done" and Path("/etc/ports").read_text() == "closed\n")
    c.that("and stops the timer", until(lambda: timer_of(run) == "inactive"))

    run = approve(phones, "close-media-lan")
    until(lambda: state_of(run) == "waiting")
    p = Path("/var/lib/zeus-root/reach/%s.json" % run)
    doc = json.loads(p.read_text())
    p.write_text(json.dumps(dict(doc, deadline=time.time() - 1)))
    until(lambda: state_of(run) == "undone")
    c.that("without a check-in the timer puts it back",
           (state_of(run), Path("/etc/ports").read_text()) == ("undone", "open\n"), state_of(run))
    c.that("and stops itself", until(lambda: timer_of(run) == "inactive"))


def killed(c, phones):
    """the runner killed while its script runs"""
    Path("/etc/slow").touch()
    run = approve(phones, "close-media-lan")
    until(lambda: Path("/etc/ports").read_text() == "closed\n")
    sh("systemctl", "kill", "--signal=KILL", "zeus-root-run.service")
    until(lambda: state_of(run) == "undone")
    c.that("is put back within its first heartbeats", (state_of(run), Path("/etc/ports").read_text()) == ("undone", "open\n"),
           state_of(run))
    c.that("the script died with it", not sh("pgrep", "-f", "sleep 60").stdout)
    c.that("the inbox is still watched", watch() == "active")
    os.unlink("/etc/slow")
    Path("/etc/stubborn").touch()                      # only root's program dies; the script would go on for a while
    run = approve(phones, "close-media-lan")
    until(lambda: Path("/etc/started").exists())
    sh("systemctl", "kill", "--kill-whom=main", "--signal=KILL", "zeus-root-run.service")
    until(lambda: state_of(run) == "undone")
    time.sleep(7)
    c.that("a script that ignores a polite stop dies too, before the put-back", (state_of(run), Path("/etc/ports").read_text())
           == ("undone", "open\n"), state_of(run))
    os.unlink("/etc/stubborn")
    run = approve(phones, "restart-bluetooth")
    until(lambda: state_of(run) in ("done", "refused"))
    c.that("and the next action runs", state_of(run) == "done", state_of(run))


def hostile(c, phones):
    """a gate that was taken over throws everything it can into the inbox"""
    code = ("import os,socket;d='/run/zeus-root/inbox/'\n"
            "for i in range(15):\n"
            "  os.mkfifo(d+'f%d'%i); os.symlink('/etc/shadow',d+'l%d'%i); os.mkdir(d+'d%d'%i)\n"
            "  s=socket.socket(socket.AF_UNIX); s.bind(d+'s%d'%i); open(d+'g%d'%i,'w').write('{')\n")
    r = sh("setpriv", "--reuid=zeus-root-gate", "--regid=zeus-root-gate", "--clear-groups", "python3", "-I", "-c", code)
    until(lambda: not os.listdir("/run/zeus-root/inbox"))
    time.sleep(1)
    c.that("root empties the inbox of links, pipes, sockets, folders and garbage",
           not os.listdir("/run/zeus-root/inbox") and len(os.listdir("/run/zeus-root/quarantine")) > 50, r)
    c.that("the inbox is still watched", watch() == "active")
    lines = Path("/var/log/zeus-root/attention.jsonl").read_text()
    c.that("no key and no file's content is in the log", "root:" not in lines)
    before = Path("/etc/ports").read_text()
    run = approve(phones, "close-media-lan")
    until(lambda: state_of(run) or Path("/var/lib/zeus-root/pause.json").exists())
    time.sleep(1)
    c.that("nothing runs after a flood", Path("/etc/ports").read_text() == before and state_of(run) in (None, "refused"),
           state_of(run))


def failing(c):
    """a runner that fails every time"""
    p = Path("/var/lib/zeus-root/opened.json")
    good = p.read_text()
    p.write_text("{")
    Path("/run/zeus-root/inbox/x").write_text("x")
    time.sleep(3)
    c.that("waits instead of spinning, and stays watched", watch() == "active" and
           show("zeus-root-run.service", "ActiveState")["ActiveState"] in ("activating", "failed"))
    p.write_text(good)
    until(lambda: not os.listdir("/run/zeus-root/work"), 15)
    c.that("and works again once it can", watch() == "active")


def terminal(answers, *argv):
    """Run zeus-root on a terminal of its own, as sudo does. (exit code, everything on the screen)."""
    import pty
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(LIBEXEC + "/zeus-root", [LIBEXEC + "/zeus-root", *argv])      # as sudo starts it
    screen = b""
    try:
        for wait_for, say in answers:
            while wait_for.encode() not in screen:
                screen += os.read(fd, 4096)
            answer = say() if callable(say) else say
            time.sleep(0.2)            # after the question: what comes before it is thrown away
            os.write(fd, answer)
        while True:
            screen += os.read(fd, 4096)
    except OSError:                    # the terminal closes with the program
        pass
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), screen.decode("utf-8", "replace")


def commands(c, phones):
    """the owner's commands on a real terminal"""
    code, text = terminal([], "keys")
    c.that("keys lists them", code == 0 and phones["close-media-lan"].key.ref in text, text)
    code, text = terminal([], "verify-log")
    c.that("verify-log finds every signature good", code == 0 and "no problem found" in text, text)
    c.that("pause", terminal([], "pause")[0] == 0 and Path("/var/lib/zeus-root/pause.json").exists())
    c.that("resume", terminal([], "resume")[0] == 0 and not Path("/var/lib/zeus-root/pause.json").exists())
    window, seen = Path("/run/zeus-root/enrol-window.json"), {}

    def while_open():
        until(window.exists)
        st = window.stat()
        import grp
        seen["file"] = (st.st_uid, grp.getgrgid(st.st_gid).gr_name, stat.S_IMODE(st.st_mode))
        seen["gate"] = call("enrol", {})
        seen["user"] = as_user("cat", str(window)).returncode
        return b"\x03"                 # Ctrl-C: the owner changed their mind
    code, text = terminal([("press Enter", b"\n"), ("pairing code is", while_open)], "enroll")
    c.that("enroll opens a window only the gate can read", seen.get("file") == (0, "zeus-root-gate", 0o640) and seen["user"], (seen, text))
    c.that("the gate passes it to the phone", seen.get("gate", [0])[0] == 200 and len(seen["gate"][1]["actions"]) == 5, seen)
    c.that("Ctrl-C closes it", code == 1 and not window.exists(), (code, text))
    r = sh("python3", "-I", LIBEXEC + "/zeus-root", "enroll", input="\nyes\nyes\n", start_new_session=True)
    c.that("enroll takes no answers from a pipe", r.returncode == 1 and "no terminal" in r.stderr and not window.exists(), r)


def broken(c):
    """an install that is half there"""
    os.rename(GATE_DIR, GATE_DIR + ".away")
    for _ in range(3):
        try:
            with connect(1) as s:
                s.recv(1)
        except OSError:
            pass
    time.sleep(2)
    os.rename(GATE_DIR + ".away", GATE_DIR)
    c.that("the gate's socket outlives a missing gate", until(lambda: tried("history")))
    os.rename("/var/log/zeus-root", "/var/log/away")
    before = int(show("zeus-root-run.service", "ExecMainPID")["ExecMainPID"])
    Path("/run/zeus-root/inbox/y").write_text("x")
    time.sleep(4)
    after = int(show("zeus-root-run.service", "ExecMainPID")["ExecMainPID"])
    c.that("a missing log folder makes the runner wait, not spin", watch() == "active" and
           show("zeus-root-run.service", "ActiveState")["ActiveState"] == "activating", (before, after))
    os.rename("/var/log/away", "/var/log/zeus-root")
    c.that("and it works again after", until(lambda: not os.listdir("/run/zeus-root/work")
                                            and not os.listdir("/run/zeus-root/inbox"), 15))


def tried(name):
    try:
        return call(name, {})[0] == 200
    except OSError:
        return False


def boot(c):
    """the boot service on an installed system"""
    r = sh("systemctl", "restart", "zeus-root-boot.service")
    c.that("ends well", r.returncode == 0, r)


def idle(c):
    """the gate's idle exit"""
    until(lambda: show("zeus-root-gate.service", "ActiveState")["ActiveState"] == "inactive", 150)
    c.that("it ends after two quiet minutes", show("zeus-root-gate.service", "ActiveState", "Result")
           == {"ActiveState": "inactive", "Result": "success"})
    c.that("and the next request starts it again", call("history", {})[0] == 200)


def run():
    c = Checks()
    try:
        c.section(folders)
        ctx, phones = install()
        c.section(sleeping)
        c.section(sandbox)
        c.section(normal, phones)
        c.section(user)
        c.section(waits, phones)
        c.section(killed, phones)
        c.section(boot)
        if "--idle" in Path("/etc/checks-args").read_text():
            c.section(idle)
        c.section(commands, phones)
        c.section(failing)
        c.section(broken)
        c.section(hostile, phones)
        c.that("no unit of ours failed for good", watch() == "active" and
               show("zeus-root-gate.socket", "ActiveState")["ActiveState"] == "active")
    except Exception:
        import traceback
        c.that("the checks ran", False, traceback.format_exc())
    if c.bad:
        c.out.write(sh("journalctl", "--no-pager", "-n", "40", "-o", "cat", "-u", "zeus-root*", "-u", "probe.service").stdout)
    c.out.write("%d failed\n" % c.bad if c.bad else "every check passed\n")
    c.out.flush()
    Path("/out/done").write_text("1" if c.bad else "0")


if __name__ == "__main__":
    {"prepare": lambda: prepare(sys.argv[2]), "run": run, "probe": probe}[sys.argv[1]]()
