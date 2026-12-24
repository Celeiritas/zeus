"""The gate's one process: takes connections from the socket systemd opened, checks each request against the rules of
design §16.4 step 5 in their order, answers once, and ends after two idle minutes.

Floods: a connection that is not root's is refused before anything is read and takes no place. A few requests are
handled at once; when all places are taken the next one is told to come back, and one device never holds more than a
third of them. Each request has one time limit for everything it sends.
"""
import collections
import os
import select
import sys
import threading
import time

from zeus_root import config
from zeus_root.ctx import GATE_SOCKET

from . import wire
from .calls import Calls, parse
from .refusal import Refused
from .who import Who, peer_uid

IDLE_S = 120
PLACES = 12
PLACES_PER_DEVICE = 4
READ_S = 5                     # everything a request sends, from the first byte of its head to the last of its body
ANSWER_S = 5
CALLS_MAX, CALLS_SPAN_S = 240, 60     # every call of one login and device together (the page polls once a second)
FAIL_PAUSE_S = 5


class Gate:
    def __init__(self, ctx, memory, idle_s=IDLE_S, read_s=READ_S, places=PLACES, say=None):
        self.ctx, self.memory, self.idle_s, self.read_s = ctx, memory, idle_s, read_s
        self.who = Who(ctx)
        self.say = say or (lambda text: print("zeus-root-gate: " + text, file=sys.stderr, flush=True))
        self.refused = collections.Counter()       # by rule; never whose, never what was sent
        self._places = threading.Semaphore(places)
        self._lock = threading.Lock()
        self._busy, self._quiet_since = 0, time.monotonic()
        self._devices = collections.Counter()
        self._calls = {}

    # --- one request ------------------------------------------------------------------------------------------------
    def _rate(self, caller):
        """5h for every call together: CALLS_MAX in CALLS_SPAN_S. Only owners get this far, so no other login can use
        them up; begin and enrol have their own, stricter counts, kept on disk."""
        now, key = time.monotonic(), (caller.login, caller.node_id)
        with self._lock:
            times = self._calls.setdefault(key, collections.deque())
            while times and now - times[0] >= CALLS_SPAN_S:
                times.popleft()
            if len(times) >= CALLS_MAX:
                raise Refused("rate")
            times.append(now)

    def _owners(self):
        try:
            return config.load_owners(self.ctx)
        except (config.ConfigInvalid, OSError):
            raise Refused("files") from None

    def respond(self, conn, deadline, held):
        """5b to 5h in their order, then the call. held collects the device whose places this request takes."""
        try:
            cfg = config.load_config(self.ctx)
        except (config.ConfigInvalid, OSError):
            raise Refused("files") from None
        head, first = wire.read_head(conn, deadline)
        call, length = wire.check_method_and_size(head)                     # 5b
        wire.check_origin(head, cfg.origin)                                 # 5c
        device = ",".join(head.all("x-forwarded-for"))[:64]                 # only to share the places; 5f decides
        with self._lock:
            if self._devices[device] >= PLACES_PER_DEVICE:
                raise Refused("crowd")
            self._devices[device] += 1
            held.append(device)
        body = parse(call, wire.read_body(conn, first, length, deadline))   # 5e
        caller = self.who.caller(head)                                      # 5f
        owners = self._owners()                                             # 5g
        if caller.login not in owners and not (call == "enrol" and not owners):
            raise Refused("owner")
        self._rate(caller)                                                  # 5h
        return getattr(Calls(self.ctx, self.memory, cfg), call)(caller, body)

    def _serve(self, conn):
        held = []
        try:
            try:
                status, obj = 200, self.respond(conn, time.monotonic() + self.read_s, held)
            except Refused as r:
                self._count(r.rule)
                status, obj = r.status, {"ok": False, "msg": r.sentence}
            except wire.Gone:
                self._count("gone")
                return
            except Exception as e:                 # the type only: a message could quote the request
                self._count("failed")
                self.say("a request failed: " + type(e).__name__)
                r = Refused("failed")
                status, obj = r.status, {"ok": False, "msg": r.sentence}
            wire.answer(conn, status, obj, time.monotonic() + ANSWER_S)
            wire.finish(conn)
        finally:
            conn.close()
            with self._lock:
                for device in held:
                    self._devices[device] -= 1
                    if self._devices[device] <= 0:
                        del self._devices[device]
                self._busy -= 1
                self._quiet_since = time.monotonic()
            self._places.release()

    def _count(self, rule):
        with self._lock:
            self.refused[rule] += 1

    def _turn_away(self, conn, rule):
        """A refusal from the accepting thread: never waits for the other end."""
        self._count(rule)
        r = Refused(rule)
        try:
            wire.answer(conn, r.status, {"ok": False, "msg": r.sentence}, time.monotonic())
        finally:
            conn.close()

    # --- the loop ---------------------------------------------------------------------------------------------------
    def _idle_left(self):
        with self._lock:
            return self.idle_s if self._busy else self._quiet_since + self.idle_s - time.monotonic()

    def accept(self, conn):
        if peer_uid(conn) != self.ctx.root_uid:                   # 5a, before anything is read
            return self._turn_away(conn, "peer")
        if not self._places.acquire(blocking=False):
            return self._turn_away(conn, "slots")
        with self._lock:
            self._busy += 1
        try:
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()
        except RuntimeError:                       # no thread to be had: the unit's limit on tasks
            with self._lock:
                self._busy -= 1
            self._places.release()
            self._turn_away(conn, "slots")

    def serve(self, listener):
        """Until nothing was asked for idle_s. A connection that arrives while this process ends stays with systemd's
        socket, which starts the next one for it. Refused strangers do not keep it awake."""
        listener.setblocking(False)
        poll = select.poll()
        poll.register(listener, select.POLLIN)
        while True:
            left = self._idle_left()
            if left <= 0:
                break
            if not poll.poll(max(1, int(min(left, 5) * 1000))):
                continue
            try:
                conn, _ = listener.accept()
            except (BlockingIOError, ConnectionError, InterruptedError):
                continue
            self.accept(conn)
        if self.refused:
            self.say("refused since the start: " + ", ".join("%s %d" % x for x in sorted(self.refused.items())))


def inherited_socket(environ, path=GATE_SOCKET):
    """The one listening socket systemd passes (LISTEN_PID, LISTEN_FDS, descriptor 3): the socket file only root can open,
    and nothing else, so a unit that was changed to listen on a port does not start the gate."""
    import socket
    if environ.get("LISTEN_PID") != str(os.getpid()) or environ.get("LISTEN_FDS") != "1":
        raise RuntimeError("no socket from systemd: the gate is started by zeus-root-gate.socket")
    listener = socket.socket(fileno=3)
    os.set_inheritable(3, False)
    if listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM or listener.getsockname() != path \
            or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
        raise RuntimeError("the socket from systemd is not " + path)
    return listener
