"""zeus-root's command line. For its units: `run`, `reach-tick <run>`, `boot`. For the owner, through his own sudo line:
`enroll`, `keys`, `revoke`, `rebind`, `pause`, `resume`, `verify-log` (and `version`).

On {{SERVER}} it runs as root from root-owned files (`/usr/bin/python3 -I`). Before anything else it clears its
environment to PATH alone (plan v2, finding 7: sudo can pass TZ, OPENSSL_CONF and more), refuses unless it runs as root,
and builds the one Ctx from constants (Ctx.system()). Tests pass their own Ctx and keep their environment.

Exit codes: 0 done (a refusal is an answer, not an error) · 1 failed, or an owner's command that did not end well (it
says what it changed; not root, not installed, a state file that does not read back, root's own files broken for a tick
or boot, lib/lock held elsewhere, a question not answered with yes, a log with problems) · 2 usage. A `run` that failed waits ctx.fail_pause_s
first: its path unit starts it again at once while the inbox is not empty, and that unit has no start limit (one would
stop every root action until somebody restarts it), so the pause is what keeps a start that fails every time from
spinning.
"""
import contextlib
import os
import signal
import sys
import threading
import time

from . import __version__, logs
from .ctx import COMMAND_PATH, FAIL_PAUSE_S, Ctx, NoTerminal

USAGE = ("usage: zeus-root enroll [<action> ...] | keys | revoke <key or device> | rebind <device> <address> | pause | "
         "resume | verify-log | version   (its units also use: run | reach-tick <run> | boot)")
# command -> (fewest, most) words after it; None: any number
ARGS = {"run": (0, 0), "reach-tick": (1, 1), "boot": (0, 0), "version": (0, 0), "enroll": (0, None), "keys": (0, 0),
        "revoke": (1, 1), "rebind": (2, 2), "pause": (0, 0), "resume": (0, 0), "verify-log": (0, 0)}
UNITS = ("run", "reach-tick", "boot")


def _clear_environment():
    for name in list(os.environ):
        del os.environ[name]
    os.environ["PATH"] = COMMAND_PATH


def _say(text):
    print("zeus-root: " + text, file=sys.stderr)


def main(argv, ctx=None):
    least, most = ARGS.get(argv[0], (None, None)) if argv else (None, None)
    if least is None or len(argv) - 1 < least or (most is not None and len(argv) - 1 > most):
        _say(USAGE)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "reach-tick" and not logs.RUN_RE.fullmatch(args[0]):
        _say(USAGE)
        return 2
    if cmd == "version":
        print(__version__)
        return 0
    if ctx is None:
        _clear_environment()
        if not hasattr(os, "geteuid") or os.geteuid() != 0:
            _say("run this as root: sudo zeus-root %s" % cmd)
            return 1
        try:
            ctx = Ctx.system()
        except RuntimeError as e:
            _say(str(e))
            if cmd == "run":
                time.sleep(FAIL_PAUSE_S)
            return 1
    if cmd not in UNITS:
        return _owner(ctx, cmd, args)
    from . import reach, runner
    try:
        if cmd == "run":
            return runner.start(ctx)
        if cmd == "reach-tick":
            return reach.tick(ctx, args[0])
        return reach.boot(ctx)
    except Exception as e:     # the unit fails, and Elaia's watch shows it; the message never quotes a record
        _say("%s failed: %s: %s" % (cmd, type(e).__name__, e))
        with contextlib.suppress(Exception):    # and the owner hears it, once an hour at most
            logs.attention(ctx, "watcher-failed", "Zeus's root side failed (%s, %s); root changes may not run until it "
                           "is looked at" % (cmd, type(e).__name__), None)
        if cmd == "run" and ctx.fail_pause_s:
            time.sleep(ctx.fail_pause_s)
        return 1


def _owner(ctx, cmd, args):
    """One of the owner's commands. What it says goes to the terminal; nothing it says holds a key id."""
    from . import commands, enroll, state
    calls = {"enroll": enroll.enroll, "keys": commands.keys, "revoke": commands.revoke, "rebind": commands.rebind,
             "pause": commands.pause, "resume": commands.resume, "verify-log": commands.verify_log}
    say = ctx.tell if cmd in ("enroll", "revoke", "rebind") else print       # what is judged stands where it is asked
    old = {}
    if threading.current_thread() is threading.main_thread():     # a closed terminal or a kill still closes the window
        old = {s: signal.signal(s, _interrupt) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        return calls[cmd](ctx, args, say)
    except (enroll.NoSitting, NoTerminal) as e:
        _say(str(e))
    except state.Busy as e:
        _say("%s; try again in a moment" % e)
    except KeyboardInterrupt:
        _say("stopped; `zeus-root keys` shows what is registered")
    except Exception as e:
        _say("%s failed: %s: %s" % (cmd, type(e).__name__, e))
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
    return 1


def _interrupt(signum, frame):
    raise KeyboardInterrupt
