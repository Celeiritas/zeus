"""The one object every zeus-root part takes: paths, account ids, the clock, the time zone, outside commands, questions.

Production builds it with `Ctx.system()` from constants only: no environment variable, option or user-writable file
changes a path, an id, a command or a limit (design §16). Tests build their own on temporary folders
(tests/root_support.py: make_ctx) and shorten the limits through it.
"""
import io
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Callable, NamedTuple, Optional

GATE_ACCOUNT = "zeus-root-gate"
GATE_SOCKET = "/run/zeus-root/gate.sock"   # systemd listens on it for the gate; root alone can open it
COMMAND_PATH = "/usr/sbin:/usr/bin"
LOCALTIME = "/etc/localtime"
FAIL_PAUSE_S = 10                      # a `run` that failed waits this long before it exits (cli.py)
ZONE_FILE_MAX = 64 * 1024              # a real zone file is a few KB


class CmdResult(NamedTuple):
    code: int
    out: str
    err: str


class NoTerminal(Exception):
    """ask() found no terminal to put the question on (a timer or a pipe, not a person at a keyboard)."""


@dataclass
class Ctx:
    etc: Path              # /etc/zeus-root: config, actions, keys, owners
    run: Path              # /run/zeus-root: inbox, enrol, work, quarantine, results
    lib: Path              # /var/lib/zeus-root: nonces, counters, reach, attention counts
    log: Path              # /var/log/zeus-root: run log, attention lines
    libexec: Path          # /usr/local/libexec/zeus-root: the listed scripts
    proc: Path             # /proc
    root_uid: int
    gate_uid: int
    gate_gid: int
    now: Callable[[], float]
    tz: Optional[tzinfo]   # Ctx.system(): the zone of /etc/localtime (server_zone); None = Python's local zone
    cmd: Callable[[list, float], CmdResult]
    ask: Callable[[str], str]
    tell: Callable[[str], None] = print    # Ctx.system(): the same terminal as ask, never a pipe or a file
    script_limit_s: float = 120
    undo_limit_s: float = 120
    lock_wait_s: float = 30
    boot: Callable[[], Optional[tuple]] = lambda: None   # (boot id, seconds since that boot), or None: not known
    fail_pause_s: float = 0                # `run` waits this long before it answers "failed" (cli.py)

    @classmethod
    def system(cls):
        """The real paths and accounts. Refuses when the gate account is missing or is root."""
        import grp
        import pwd
        try:
            gate_uid = pwd.getpwnam(GATE_ACCOUNT).pw_uid
            gate_gid = grp.getgrnam(GATE_ACCOUNT).gr_gid
        except KeyError:
            raise RuntimeError("no " + GATE_ACCOUNT + " account: zeus-root is not installed") from None
        if gate_uid == 0 or gate_gid == 0:
            raise RuntimeError(GATE_ACCOUNT + " must not be root")
        return cls(etc=Path("/etc/zeus-root"), run=Path("/run/zeus-root"), lib=Path("/var/lib/zeus-root"),
                   log=Path("/var/log/zeus-root"), libexec=Path("/usr/local/libexec/zeus-root"), proc=Path("/proc"),
                   root_uid=0, gate_uid=gate_uid, gate_gid=gate_gid, now=time.time, tz=server_zone(),
                   cmd=run_command, ask=ask_terminal, tell=tell_terminal, boot=boot_clock, fail_pause_s=FAIL_PAUSE_S)


def server_zone(path=LOCALTIME):
    """The server's zone read from /etc/localtime itself (root-owned), never from TZ: sudo passes TZ through, so a
    normal user could otherwise shift every time zeus-root writes (Z2a hostile review, finding 7). Each moment keeps
    its own offset, so summer time comes out right.

    The file is read whole (at most ZONE_FILE_MAX bytes) and parsed from memory by a reader that refuses to read past
    its end: CPython's zoneinfo reads a version 2 footer one byte at a time until a newline and loops for ever when the
    file ends first, and raises struct.error or AssertionError on some cut files (re-check R2). It is parsed by the
    pure-Python zoneinfo, never the C one: on a well-formed file whose every zone type is marked summer time the C one
    reads out of bounds and kills the process, which no except can catch (0.8.1 re-check, finding 1). The zone must
    then give the time now: an offset of 24 h or more cannot, and iso() falls back to UTC for any later moment it
    cannot give. A missing, unreadable, oversized or damaged file, or an error while parsing or using it, gives UTC: a
    wrong offset in a log line is better than a runner that never starts."""
    try:
        with open(path, "rb") as f:
            data = f.read(ZONE_FILE_MAX + 1)
    except OSError:
        return timezone.utc
    if len(data) > ZONE_FILE_MAX:
        return timezone.utc
    try:
        from zoneinfo._zoneinfo import ZoneInfo       # the pure-Python class, see above
        zone = ZoneInfo.from_file(_NoReadPastEnd(data))
        datetime.fromtimestamp(time.time(), zone).isoformat()
        return zone
    except Exception:
        return timezone.utc


class _NoReadPastEnd(io.BytesIO):
    """A zone file in memory whose read(n) raises EOFError when fewer than n bytes are left (n < 0 reads the rest)."""

    def read(self, n=-1):
        b = super().read(n)
        if n is not None and n >= 0 and len(b) < n:
            raise EOFError("the zone file ends early")
        return b


def boot_clock(path="/proc/sys/kernel/random/boot_id"):
    """(this boot's id, seconds since it began, sleep included): a clock nobody sets, so a correction of the wall clock
    cannot move a deadline taken from it. None when it cannot be read."""
    try:
        with open(path, encoding="ascii") as f:
            name = f.read(64).strip()
        return (name, time.clock_gettime(time.CLOCK_BOOTTIME)) if name else None
    except (OSError, ValueError, AttributeError):
        return None


def _text(b):
    return b.decode("utf-8", "replace") if b else ""


def run_command(argv, timeout):
    """One outside command (systemctl, tailscale): absolute path, fixed argv, PATH only, cwd /, no stdin, no shell.
    A timeout answers 124 and a program that can't start 127, as the shell's `timeout` and `command` do."""
    if not argv or not all(isinstance(a, str) for a in argv) or not argv[0].startswith("/"):
        raise ValueError("a command is a list of strings starting with an absolute path")
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, cwd="/",
                           env={"PATH": COMMAND_PATH}, close_fds=True)
    except subprocess.TimeoutExpired as e:
        return CmdResult(124, _text(e.stdout), "timed out after %g s" % timeout)
    except OSError as e:
        return CmdResult(127, "", "could not start: " + (e.strerror or type(e).__name__))
    return CmdResult(p.returncode, _text(p.stdout), _text(p.stderr))


def ask_terminal(prompt):
    """Put one question on the controlling terminal and read one line back. Never stdin, which a caller can fill
    from a pipe: the typed questions of `enroll` must come from a person. What was typed before the question was on
    screen is thrown away, so a pasted block cannot answer it. (A program that runs its own terminal still can; root
    cannot tell.) No terminal raises NoTerminal."""
    import termios
    try:
        with open("/dev/tty", "w", encoding="utf-8") as out, \
                open("/dev/tty", encoding="utf-8", errors="replace") as inp:
            termios.tcflush(inp.fileno(), termios.TCIFLUSH)
            out.write(prompt)
            out.flush()
            line = inp.readline()
    except OSError:
        raise NoTerminal("no terminal: run this in a terminal") from None
    if not line:
        raise NoTerminal("the terminal closed")
    return line.rstrip("\r\n")


def tell_terminal(text):
    """Say something to the owner on the terminal the questions are on. Not stdout: `| tee` would leave a pairing code in
    a file, and a wrapper could hide or change what the owner is asked to judge."""
    try:
        with open("/dev/tty", "w", encoding="utf-8") as out:
            out.write(text + "\n")
    except OSError:
        raise NoTerminal("no terminal: run this in a terminal") from None


def iso(ctx, t):
    """ISO 8601 to the second with the offset of ctx.tz at that moment, e.g. 2026-11-11T19:05:00-05:00. A moment the
    zone cannot give (a damaged file's offset of 24 h or more raises ValueError) is given in UTC instead."""
    if ctx.tz is None:
        return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")
    try:
        return datetime.fromtimestamp(t, ctx.tz).isoformat(timespec="seconds")
    except Exception:
        return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")
