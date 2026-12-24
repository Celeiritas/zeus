"""`python3 -I` on the installed gate: started by zeus-root-gate.service with the socket of zeus-root-gate.socket."""
import os
import sys
import time
from pathlib import Path

from zeus_root.ctx import COMMAND_PATH, Ctx

from .server import FAIL_PAUSE_S, Gate, inherited_socket
from .store import Store

STATE = Path("/var/lib/zeus-root-gate")


def main():
    given = {k: os.environ.get(k, "") for k in ("LISTEN_PID", "LISTEN_FDS")}
    for name in list(os.environ):
        del os.environ[name]
    os.environ["PATH"] = COMMAND_PATH
    os.umask(0o077)
    try:
        ctx = Ctx.system()
        if os.geteuid() != ctx.gate_uid or os.getegid() != ctx.gate_gid:
            raise RuntimeError("the gate runs only as its own account")
        listener = inherited_socket(given)
        say = lambda text: print("zeus-root-gate: " + text, file=sys.stderr, flush=True)  # noqa: E731
        Gate(ctx, Store(STATE, ctx.now, say), say=say).serve(listener)
    except (RuntimeError, OSError) as e:
        # A connection that waits starts the gate again at once, so a gate that cannot work waits before it ends.
        print("zeus-root-gate: %s: %s" % (type(e).__name__, e), file=sys.stderr, flush=True)
        time.sleep(FAIL_PAUSE_S)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
