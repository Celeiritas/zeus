"""The reach check (design §16.4 step 8, private design 5.6, plan Task 8, contract §8b and §8e).

After a successful run of an entry that can cut the phone off, root writes lib/reach/<run>.json (root 600) with the
deadline (now + 600 s) and starts zeus-root-reach@<run>.timer, a once-a-minute heartbeat; the deadline itself lives
on disk. A check-in (a `reach` record from the approving login and device, before the deadline) keeps the change.
Without one, at the deadline the paired undo runs by itself: at the tick, at the next runner start if a timer was
lost, or at boot. A running game (when the undo has `game_check`) delays it by at most config's `reach_game_max_s`;
a check-in after the deadline keeps nothing, also during that delay or while root's own files are broken (review N1).

One log line per try, written when it is final (D6): the run's line waits in its reach file (`pending`) and is
written with `reach` = kept, undone or superseded; a put-back's undo writes its own line too. Callers hold
state.lock(ctx): the runner for a whole start, tick and boot take it themselves (boot starts the timers first, without
it). A wait that is kept or superseded says so in its reach file (`final`) before its line is written, so a crash
before the move to reach/done/ neither loses the line nor lets a put-back follow it: whoever finds that file next
finishes it (the line only if the log does not hold it yet; review S4). A waiting file stays in place while a
put-back's undo runs, so a crash in the middle puts back again at the next tick (the pairs' undos are idempotent);
it moves to reach/done/ once its lines are written.

The reach file is on disk before the script starts (`armed`, Z3): a script that can cut the phone off may be cut off
itself (a crash, a power cut) after it changed the network and before root noted anything. Only the start that holds
lib/lock runs scripts, so whoever holds the lock and finds an armed file knows that its start ended before the
run was finished, and the script with it (the units kill what is left with SIGKILL): the change may be half done, no
check-in can keep it, and it is put back at once ("root stopped before it was finished"), also while a game runs:
the phone may be cut off and cannot rescue it, so waiting helps nobody (design §16.7).

What root decides about a wait (its deadline after a restart, kept, superseded, its undo ran) goes into its reach file before
anything follows from it. When the disk takes no write, it goes into a note in /run/zeus-root/reach instead (root only, in
memory, gone with the next boot), and every look reads that note first (_look). So a full disk never makes root forget,
within a boot, what it decided; a look after the next boot starts from the reach file.

A deadline is kept on two clocks: the wall clock, and the seconds since this boot, which nobody sets. Whichever passes
first counts, so a wall clock that ran ahead when the wait began, and was set right since, no longer puts back late.
The game's delay counts the same way, so no correction of the clock makes it longer than `reach_game_max_s`.
"""
import contextlib
import os

from . import canon, games, logs, state
from .ctx import iso
from .webauthn import Refusal

REACH_S = 600
REMIND_S = 300
SYSTEMCTL = "/usr/bin/systemctl"
TIMER = "zeus-root-reach@%s.timer"
TIMER_TIMEOUT_S = 30
# canon.require wants exactly these keys, so a wait left open by an older zeus-root would not read back after an
# upgrade that changes them (boot and every runner start then stop on state.Broken): a change ships with a migration.
DOC_SCHEMA = {"run": str, "action": str, "undo": str, "node_id": str, "login": str, "deadline": (int, float),
              "remind_at": (int, float), "game_wait_start": (int, float, type(None)),
              "game_wait_boot": (int, float, type(None)), "pending": dict,
              "final": (str, type(None)), "armed": bool, "boot_id": (str, type(None)),
              "boot_deadline": (int, float, type(None)), "n": int, "undone": (dict, type(None)),
              "covered": (str, type(None))}       # an older run of its pair, put back after this one's own undo had failed
UNDONE_SCHEMA = {"ran": bool, "ok": bool, "reason": str, "out": (dict, type(None)), "missed": list}   # missed: see _cover
FINALS = ("kept", "superseded")
CRASHED = "root stopped before it was finished"


def _folder(ctx):
    return ctx.lib / "reach"


def _path(ctx, run):
    if not isinstance(run, str) or not logs.RUN_RE.fullmatch(run):
        raise ValueError("not a run id")
    return _folder(ctx) / (run + ".json")


def _load(path):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    return _doc(path, raw)


def _doc(path, raw):
    try:
        doc = canon.strict_loads(raw)
        canon.require(doc, DOC_SCHEMA)
        if doc["undone"] is not None:
            canon.require(doc["undone"], UNDONE_SCHEMA)
    except canon.Malformed:
        raise state.Broken(path.name + " does not read back") from None
    if path.name != doc["run"] + ".json":
        raise state.Broken(path.name + " names another run")
    if doc["final"] is not None and doc["final"] not in FINALS:
        raise state.Broken(path.name + " has an unknown final")
    return doc


def _save(ctx, doc):
    state.write_file(_path(ctx, doc["run"]), canon.canonical(doc) + b"\n", 0o600)
    _forget(ctx, doc["run"])


def _note_path(ctx, run):
    return ctx.run / "reach" / _path(ctx, run).name


def _forget(ctx, run):
    with contextlib.suppress(OSError):
        os.unlink(_note_path(ctx, run))


def _keep(ctx, doc):
    """Write a decision down: in the reach file, or in this boot's note when the disk takes none. Raises OSError only when
    neither works. True when it is on disk."""
    try:
        _save(ctx, doc)
        return True
    except OSError:
        path = _note_path(ctx, doc["run"])
        os.makedirs(path.parent, mode=0o700, exist_ok=True)
        state.write_file(path, canon.canonical(doc) + b"\n", 0o600)
        return False


def _look(ctx, run):
    """The wait of a run as root last decided it: this boot's note when there is one, else the reach file; but a file that
    says how the wait ended is never older than the note (a kill between the two leaves both). None: it waits no more. A reach file that cannot be read just now does not matter while there is a note."""
    path, note = _path(ctx, run), None
    with contextlib.suppress(FileNotFoundError):
        note = _doc(path, _note_path(ctx, run).read_bytes())
    try:
        doc = _load(path)
    except OSError:
        if note is None:
            raise
        return note
    return doc if doc is None or note is None or doc["final"] is not None or doc["undone"] is not None else note


def _names(ctx):
    """The run id of every wait in reach/ by its file name alone (r + 20 hex + .json, a plain file): nothing is
    parsed, so a file that does not read back cannot keep the others' timers from starting at boot."""
    with os.scandir(_folder(ctx)) as it:
        return sorted(e.name[:-5] for e in it if e.name.endswith(".json") and logs.RUN_RE.fullmatch(e.name[:-5])
                      and e.is_file(follow_symlinks=False))


def waiting(ctx):
    """[(path, doc)] of every run that waits for a check-in, the newest run first: put-backs must take changes off in
    the opposite order they were made in, or the older undo would be undone by the newer one (Z3 review). Raises
    state.Broken on the first file that does not read back."""
    out = []
    for run in _names(ctx):
        doc = _look(ctx, run)
        if doc is not None:
            out.append((_path(ctx, run), doc))
    return sorted(out, key=lambda pd: (-pd[1]["n"], pd[1]["run"]))


def _scan(ctx):
    """(waiting() without the files that do not read back or open, the runs that did not open). Another wait's trouble is not
    this one's; but one that does not open may say something about it. One that does not read back never will."""
    out, closed = [], set()
    for run in _names(ctx):
        try:
            doc = _look(ctx, run)
        except state.Broken:
            continue
        except OSError:
            closed.add(run)
            continue
        if doc is not None:
            out.append((_path(ctx, run), doc))
    return sorted(out, key=lambda pd: (-pd[1]["n"], pd[1]["run"])), closed


def _readable(ctx):
    return _scan(ctx)[0]


def _timer(ctx, verb, run):
    """systemctl start or stop of the run's timer (the run id is root's own, checked against RUN_RE)."""
    _path(ctx, run)
    return ctx.cmd([SYSTEMCTL, verb, TIMER % run], TIMER_TIMEOUT_S).code == 0


def _pair(doc):
    return {doc["action"], doc["undo"]}


def _superseded(docs):
    """The runs that a newer run of their pair, which ended well, followed: never put back, whether or not that could be
    written down yet."""
    return {doc["run"] for _, doc in docs if doc["final"] is None and any(
        d["n"] > doc["n"] and not d["armed"] and _pair(d) == _pair(doc) for _, d in docs)}


class _Unsettled(OSError):
    """A wait that says something about another one may not go before that one is settled on disk."""


def _close(ctx, path, doc):
    """Move a finished wait to reach/done/ (made on first use, root 700) and stop its timer. Not while it is still the
    evidence for another of its pair: an older one it superseded, or a newer one whose undo must not run any more because
    this one's ran after it."""
    docs, closed = _scan(ctx)
    if closed - {doc["run"]}:
        raise _Unsettled("%s does not open, so nobody knows yet whether it needs this one" % min(closed))
    for _, d in docs:
        if d["final"] is None and _pair(d) == _pair(doc) and (
                d["n"] < doc["n"] and not doc["armed"] or d["n"] > doc["n"] and d["armed"] and doc["undone"] is not None):
            raise _Unsettled("%s is not settled yet" % d["run"])
    done = _folder(ctx) / "done"
    os.makedirs(done, mode=0o700, exist_ok=True)
    os.replace(path, done / path.name)
    _forget(ctx, doc["run"])
    state._fsync_dir(_folder(ctx))
    _timer(ctx, "stop", doc["run"])


def _adopt(ctx, doc):
    """A wait from before a restart gets this boot's clock: never more than its full 10 minutes from now, whatever the
    wall clock says (a dead clock battery, or another system that sets local time, brings it back hours behind)."""
    boot = ctx.boot()
    if boot is None or doc["boot_id"] == boot[0]:
        return doc
    now = ctx.now()
    deadline = min(doc["deadline"], now + REACH_S)
    doc = dict(doc, deadline=deadline, remind_at=min(doc["remind_at"], deadline - REMIND_S), boot_id=boot[0],
               boot_deadline=boot[1] + deadline - now)
    try:
        _keep(ctx, doc)
    except OSError:                   # not noted, so every look comes here again: only a fixed moment of this boot's own
        doc = dict(doc, boot_deadline=min(doc["boot_deadline"], REACH_S))       # clock ends the wait, whatever the wall clock does
    return doc


class _Each:
    """Do every one of several things although some cannot write (a full disk): the first OSError is raised at the end, so
    the unit still fails and Elaia's watch shows it."""

    def __init__(self):
        self.error = None

    def __call__(self, fn, *args):
        try:
            return fn(*args)
        except OSError as e:
            self.error = self.error or e
            return None

    def end(self):
        if self.error is not None:
            raise self.error


def _passed(ctx, doc):
    """Has the wait's deadline passed, on either clock? One that already waits for a game to end has passed for good."""
    if ctx.now() >= doc["deadline"] or doc["game_wait_start"] is not None:
        return True
    boot = ctx.boot()
    return boot is not None and doc["boot_id"] == boot[0] and boot[1] >= doc["boot_deadline"]


def _write_wait(ctx, run, entry, seen, pending_line, armed):
    now, boot, (others, closed) = ctx.now(), ctx.boot(), _scan(ctx)
    if armed and closed:              # its number would be a guess, and the order of the put-backs with it
        raise OSError("another wait does not open")
    n = next((d["n"] for _, d in others if d["run"] == run), None)       # begin() keeps the number arm() gave
    if n is None:
        n = 1 + max((d["n"] for _, d in others), default=0)
    doc = {"run": run, "action": entry.id, "undo": entry.undo, "node_id": seen["node_id"], "login": seen["login"],
           "deadline": now + REACH_S, "remind_at": now + REMIND_S, "game_wait_start": None, "game_wait_boot": None,
           "pending": pending_line, "final": None, "armed": armed, "boot_id": boot[0] if boot else None,
           "boot_deadline": boot[1] + REACH_S if boot else None, "n": n, "undone": None,
           "covered": None}
    logs.assert_no_ids(doc)
    _save(ctx, doc)
    return doc


def arm(ctx, run, entry, seen, pending_line):
    """Before the script of an entry that can cut the phone off: the reach file (`armed`) and its timer, so the change is
    put back even when this start dies while the script runs. pending_line is what the log will say then. False when
    either failed: then the script must not start, because after a cut-off nothing else would come to put it back (the
    phone cannot reach the gate, so no next start; Z3 review)."""
    try:
        _write_wait(ctx, run, entry, seen, pending_line, True)
        if _timer(ctx, "start", run):
            return True
    except OSError:
        pass
    with contextlib.suppress(OSError):
        disarm(ctx, run)
    return False


def disarm(ctx, run):
    """The script ended and there is nothing to wait for (it stopped before the change, or its undo ran)."""
    try:
        os.unlink(_path(ctx, run))
    except FileNotFoundError:
        pass
    _forget(ctx, run)
    state._fsync_dir(_folder(ctx))
    _timer(ctx, "stop", run)


def begin(ctx, run, entry, seen, pending_line):
    """Start the wait for a run that just succeeded: the reach file (no longer armed), the timer, the result `waiting`
    with its deadline and the reminder's time (deadline - 300 s). A timer that does not start writes a
    `watcher-failed` line: the wait then ends at the next runner start or at boot."""
    doc = _write_wait(ctx, run, entry, seen, pending_line, False)
    logs.write_result(ctx, run, action=entry.id, state="waiting", deadline=iso(ctx, doc["deadline"]),
                      remind_at=iso(ctx, doc["remind_at"]))
    if not _timer(ctx, "start", run):
        logs.attention(ctx, "watcher-failed", "The reach check's timer for %s did not start; it is put back at the "
                       "next start or restart unless your phone checks in" % entry.title, run)


def _final_line_written(ctx, run):
    """Whether the run log already holds the run's line with its reach outcome (a finish that crashed after it)."""
    return any(obj is not None and obj.get("run") == run and "reach" in obj
               for _, _, obj, _ in logs.iter_run_lines(ctx))


def _finish(ctx, path, doc, final, loaded):
    """End a wait that was kept or superseded: `final` in the reach file first (one atomic write), then the run's
    line, the result, the move to reach/done/ and the timer's stop. A file that already says final keeps what it says
    and is only finished: its line is written only when the log does not hold it yet (review S4)."""
    if doc["final"] is None:
        doc = dict(doc, final=final)
        _keep(ctx, doc)
    if not _final_line_written(ctx, doc["run"]):
        logs.append_run(ctx, dict(doc["pending"], reach=doc["final"]))
    if doc["final"] == "kept":
        logs.write_result(ctx, doc["run"], state="done", deadline=None, remind_at=None, **_known(doc))
    else:
        logs.write_result(ctx, doc["run"], state="superseded", deadline=None, remind_at=None, **_known(doc),
                          sentence="%s was followed by a newer run, so it is not put back."
                          % _title(loaded, doc["action"]))
    _close(ctx, path, doc)


def check_in(ctx, rec, loaded=None):
    """A check-in record (D3): True when its run waits, its deadline has not passed, and seen.node_id and seen.login
    are the approver's (never for an armed file, whose script did not end); the run's line is written with reach
    `kept`, the result says done, the wait ends. False for anything else (the runner logs it as garbage); the run still
    waits, and a late one is put back (review N1). A wait a crash left half finished is finished as its file says."""
    path = _path(ctx, rec["run"])
    doc = _look(ctx, rec["run"])
    if doc is not None and doc["final"] is None:
        doc = _adopt(ctx, doc)
    if doc is None or rec["seen"]["node_id"] != doc["node_id"] or rec["seen"]["login"] != doc["login"]:
        return False
    if doc["final"] is None and (doc["armed"] or doc["undone"] is not None or _passed(ctx, doc)
                                 or doc["run"] in _superseded(_readable(ctx))):
        return False
    _finish(ctx, path, doc, "kept", loaded)
    return doc["final"] in (None, "kept")


def supersede(ctx, entry, loaded, run=None):
    """After a done run of `entry` (`run`, whose own armed file is left alone): a waiting check of its pair, or of the
    same action, is superseded (S10), so a put-back never undoes a newer run and at most one check waits per pair."""
    names = {entry.id, entry.undo} - {None}
    for path, doc in reversed(waiting(ctx)):                   # the oldest first, as in _sweep
        if doc["action"] in names and doc["run"] != run:
            _finish(ctx, path, doc, "superseded", loaded)


def _sweep(ctx, loaded):
    """Finish what a start that died between begin() and supersede() left: an older wait of a pair whose newer run is
    done (no longer armed) is superseded."""
    docs, each = _readable(ctx), _Each()
    over = _superseded(docs)
    for path, doc in sorted(docs, key=lambda pd: pd[1]["n"]):          # the oldest first: a newer one is its evidence
        if doc["run"] in over:
            each(_finish, ctx, path, doc, "superseded", loaded)
    each.end()


def after_crash(ctx, run):
    """What a run whose result still says running is really doing, after its start died: "put-back" (its script was cut
    off, so a put-back follows), "waiting" (it had ended well and waits for the phone: its result is written now, or
    the gate would pass no check-in on), or None (nothing waits). A file that does not read back answers "put-back":
    its own tick says what is wrong, and nobody is told that nothing will be put back."""
    try:
        doc = _look(ctx, run)
    except state.Broken:
        return "put-back"
    if doc is None:
        return None
    if doc["armed"]:
        return "put-back"
    if doc["final"] is None:
        _say_waiting(ctx, doc)
    return "waiting"


def _known(doc):
    """A result's fields that only the reach file still knows after a restart has emptied results/."""
    return {"action": doc["action"], "started": doc["pending"].get("started")}


def _say_waiting(ctx, doc):
    logs.write_result(ctx, doc["run"], state="waiting", deadline=iso(ctx, doc["deadline"]),
                      remind_at=iso(ctx, doc["remind_at"]), **_known(doc))


def _title(loaded, action):
    a = loaded.actions.get(action) if loaded is not None else None
    return a.title if a is not None else action


def _game_minutes(loaded):
    return max(1, round(loaded.cfg.reach_game_max_s / 60))


def _game_waited(ctx, doc):
    """How long this put-back has waited for a game, on whichever clock says longer; the first call notes the start on
    both. A start later than now (the wall clock was set back) counts from now on, unless the boot clock knows. When
    the start cannot be noted (a full disk) the wait is over: a game never costs more than its 15 minutes."""
    now, boot = ctx.now(), ctx.boot()
    same_boot = boot is not None and doc["boot_id"] == boot[0]
    if doc["game_wait_start"] is None:
        try:
            _keep(ctx, dict(doc, game_wait_start=now, game_wait_boot=boot[1] if same_boot else None))
        except OSError:
            return float("inf")
        return 0
    waited = now - doc["game_wait_start"]
    if same_boot and doc["game_wait_boot"] is not None:
        return max(waited, boot[1] - doc["game_wait_boot"])
    if waited < 0:
        _keep(ctx, dict(doc, game_wait_start=now))
        return 0
    return waited


def _handle(ctx, path, doc, loaded, after_restart):
    """One waiting check at this moment: a file that says final is finished (never put back); otherwise nothing
    before the deadline; after it, put back, except while a game runs (the undo has game_check) for at most
    reach_game_max_s from the first time one was seen running. An armed file has neither: its start died, and it is put
    back at once. True when a put-back ran."""
    if doc["final"] is not None:
        _finish(ctx, path, doc, doc["final"], loaded)
        return False
    docs, closed = _scan(ctx)
    if doc["run"] in _superseded(docs):       # what _sweep could not finish: never put back all the same
        _finish(ctx, path, doc, "superseded", loaded)
        return False
    if doc["undone"] is not None:             # its undo ran already; only the writing was cut off
        put_back(ctx, path, doc, loaded, doc["undone"]["reason"])
        return False
    if not doc["armed"] and not _passed(ctx, doc):
        return False
    if not doc["armed"] and closed - {doc["run"]} and not _passed(ctx, _later(doc, REMIND_S)):
        # it may be the newer run that followed this one. Asked again each minute; five minutes past the deadline the phone,
        # which may be cut off, counts more
        raise _Unsettled("%s does not open, so nobody knows yet whether it followed %s" % (min(closed), doc["run"]))
    if after_restart:
        put_back(ctx, path, doc, loaded, CRASHED if doc["armed"] else "no check-in, after a restart")
        return True
    undo = loaded.actions.get(doc["undo"])
    if not doc["armed"] and undo is not None and undo.game_check and loaded.cfg.reach_game_max_s > 0:
        if games.running(ctx, loaded.cfg.games) is not None:
            if _game_waited(ctx, doc) < loaded.cfg.reach_game_max_s:
                return False
            put_back(ctx, path, doc, loaded, "no check-in, after %d minutes of game" % _game_minutes(loaded))
            return True
    put_back(ctx, path, doc, loaded, CRASHED if doc["armed"] else "no check-in")
    return True


def _undone(ran, ok, reason, out):
    return {"ran": ran, "ok": ok, "reason": reason, "out": None if out is None else {
        "exit": out.exit, "secs": out.secs, "staged": out.staged, "timed_out": out.timed_out}, "missed": []}


def note_undone(ctx, run, out):
    """The runner undid a change that failed: its armed wait must not undo it once more."""
    with contextlib.suppress(OSError, state.Broken):
        doc = _look(ctx, run)
        if doc is not None:
            _keep(ctx, dict(doc, undone=_undone(True, True, CRASHED, out)))


def _later(doc, secs):
    return dict(doc, deadline=doc["deadline"] + secs, boot_deadline=None if doc["boot_deadline"] is None else
                doc["boot_deadline"] + secs, game_wait_start=None)


def _cover(ctx, doc):
    """An undo just worked. A newer change of the pair whose own undo failed before, and could not be noted, is off with it:
    the setting is as it was before both, so that undo is not tried again (it would change it once more). One that does not
    open just now is noted here as missed, and is covered when it does (_missed)."""
    docs, closed = _scan(ctx)
    if closed:
        doc = dict(doc, undone=dict(doc["undone"], missed=sorted(closed)))
        with contextlib.suppress(OSError):
            _keep(ctx, doc)
    for _, d in docs:
        if d["n"] > doc["n"] and d["armed"] and d["final"] is None and d["undone"] is None and _pair(d) == _pair(doc):
            _keep(ctx, dict(d, covered=doc["run"]))
    return doc


def _missed(ctx, doc):
    """The older run of its pair whose undo worked while this one's file did not open, or None."""
    return next((d["run"] for _, d in _readable(ctx) if d["n"] < doc["n"] and _pair(d) == _pair(doc) and doc["armed"]
                 and d["undone"] is not None and d["undone"]["ok"] and doc["run"] in d["undone"]["missed"]), None)


def _finish_covered(ctx, path, doc, loaded):
    """End a wait that an older one's put-back set right. It says what its own undo really did: tried and failed, or never
    started; and that the change is off all the same."""
    from . import runner
    run, res = doc["run"], None
    with contextlib.suppress(state.Broken, OSError):
        res = logs.read_result(ctx, run)
    ran = bool(res is not None and res["undo_ran"])
    logs.write_result(ctx, run, state="undone", deadline=None, remind_at=None, undo_ran=ran, undo_ok=None,
                      sentence="%s was put back together with an earlier change." % _title(loaded, doc["action"]), **_known(doc))
    if not _final_line_written(ctx, run):
        logs.append_run(ctx, dict(doc["pending"], reach="undone", covered=doc["covered"]))
    urun = runner.undo_run_id(run)
    if not any(x is not None and x.get("run") == urun and x.get("of") == run for _, _, x, _ in logs.iter_run_lines(ctx)):
        logs.append_run(ctx, {"run": urun, "of": run, "action": doc["undo"], "outcome": "failed",
                              "reason": "put back with %s" % doc["covered"], "undo_ran": ran})
    _close(ctx, path, doc)


def put_back(ctx, path, doc, loaded, reason):
    """Run the paired undo for a run nobody checked in for (the caller holds the lock): its own run id "u"+run[1:],
    its own limit, the same checks as any run (the script's hash; never a game check here, the caller decided).
    Lines: the run's pending line with reach `undone` (`undo-failed` when the undo did not run or failed, so the line
    never says undone while the result says failed), and the undo's own line with the reason. Result `undone` (or
    `failed` when the undo failed). One attention line: `put-back`, or `undo-failed` when it failed. What the undo did
    is noted in the reach file before any line is written, so a start that dies or cannot write (a full disk) finishes
    the writing later and does not run the undo again. When even that note fails, this boot's note in /run
    holds that an undo worked, and it is not run again before a restart. One that failed while the disk takes no write is
    tried again at every tick: that may be why it failed, and the phone may be cut off. But not once an older change of its
    pair was put back after it (_cover)."""
    from . import runner
    run = doc["run"]
    urun = runner.undo_run_id(run)
    title = _title(loaded, doc["action"])
    undo = loaded.actions.get(doc["undo"])
    if doc["undone"] is None and doc["covered"] is None:
        doc = dict(doc, covered=_missed(ctx, doc))
    if doc["undone"] is None and doc["covered"] is not None:
        return _finish_covered(ctx, path, doc, loaded)
    written = doc["undone"] is not None
    if not written:
        out, ran = None, False
        if undo is not None:
            try:
                out = runner.run_entry(ctx, undo, urun, ctx.undo_limit_s, runner.log_path(ctx, urun))
                ran = out.started             # an undo that could not start did not run (review N7)
            except Refusal:
                pass
        ok = ran and out.exit == 0 and not out.timed_out
        doc = dict(doc, undone=_undone(ran, ok, reason, out))
        with contextlib.suppress(OSError):
            _keep(ctx, doc) if ok else _save(ctx, doc)
        if ok:
            with contextlib.suppress(OSError):
                doc = _cover(ctx, doc)
    ran, ok = doc["undone"]["ran"], doc["undone"]["ok"]
    why = (CRASHED if reason == CRASHED else "your phone did not check in"
           + ("" if reason == "no check-in" else " (%s)" % reason[len("no check-in, "):]))
    # the result first: it is in memory (/run), so the key page tells the truth on a full disk too
    if ok:
        logs.write_result(ctx, run, state="undone", deadline=None, remind_at=None, undo_ran=True, undo_ok=True,
                          sentence="%s was put back: %s." % (title, why), **_known(doc))
    else:
        logs.write_result(ctx, run, state="failed", deadline=None, remind_at=None, undo_ran=ran, undo_ok=False,
                          sentence="%s could not be put back after %s: its undo failed." % (title, why), **_known(doc))
    said = written                    # a wait that cannot be closed yet comes here at every tick: the owner is told once
    if not (written and _final_line_written(ctx, run)):
        said = False
        logs.append_run(ctx, dict(doc["pending"], reach="undone" if ok else "undo-failed"))
    if not (written and any(x is not None and x.get("run") == urun and x.get("of") == run
                            for _, _, x, _ in logs.iter_run_lines(ctx))):
        said = False
        logs.append_run(ctx, dict({"run": urun, "of": run, "action": doc["undo"], "outcome": "undone" if ok else
                                   "failed", "reason": reason, "undo_ran": ran}, **(doc["undone"]["out"] or {})))
    if said:
        pass
    elif ok:
        logs.attention(ctx, "put-back", "%s was put back: %s" % (title, why), run)
    else:
        logs.attention(ctx, "undo-failed", "%s could not be put back: its undo failed" % title, run)
    _close(ctx, path, doc)


def due(ctx, loaded):
    """Every waiting check whose deadline passed (a lost timer), as a tick would; the runner calls it under its lock
    before it takes the inbox. Returns how many put-backs ran. A reach file that does not read back raises
    state.Broken: the start fails (Elaia's watch shows it) and every other wait's own timer still ticks."""
    each = _Each()
    each(_sweep, ctx, loaded)
    docs = each(waiting, ctx)
    n = sum(1 for path, doc in (_readable(ctx) if docs is None else docs)
            if each(_handle, ctx, path, _adopt(ctx, doc) if doc["final"] is None else doc, loaded, False))
    each.end()
    return n


@contextlib.contextmanager
def _locked_or_none(ctx):
    lock = state.lock(ctx)
    try:
        lock.__enter__()
    except state.Busy as e:
        if type(e) is not state.Busy:
            raise
        yield False
        return
    try:
        yield True
    finally:
        lock.__exit__(None, None, None)


def tick(ctx, run):
    """zeus-root reach-tick <run>, once a minute from its timer. A run that no longer waits stops its timer; one whose
    file says final is finished. The lock held elsewhere (a start, a command) means: nothing now, the next tick tries
    again. Root's own files broken: no put-back runs (nothing runs, design §16.3); the next tick tries again. Returns
    the exit code."""
    from . import runner
    path = _path(ctx, run)
    with _locked_or_none(ctx) as held:
        if not held:
            return 0
        early, each = runner.load_or_problem(ctx, False)[0], _Each()
        each(_sweep, ctx, early)
        if early is not None:             # a newer change that was cut off comes off before an older one
            for p, d in sorted(_readable(ctx), key=lambda pd: -pd[1]["n"]):
                if d["armed"] and d["final"] is None and d["run"] != run:
                    each(_handle, ctx, p, _adopt(ctx, d), early, False)
        doc = _look(ctx, run)
        if doc is None:
            _timer(ctx, "stop", run)
            each.end()
            return 0
        if doc["final"] is None:
            doc = _adopt(ctx, doc)
        if doc["final"] is None and doc["undone"] is None and not doc["armed"] and not _passed(ctx, doc):
            each.end()
            return 0
        loaded, problem = runner.load_or_problem(ctx, False)
        if doc["final"] is None and problem is not None:
            logs.attention(ctx, "file-rules", "Root's own files break the ownership or mode rules (%s); a put-back "
                           "waits until they are fixed" % problem, run)
            return 1
        each(_handle, ctx, path, doc, loaded, False)
        each.end()
    return 0


def _title_of(ctx, loaded, run):
    """The action's title for a run's wait, or the run id when its file does not read back, does not open (an OSError:
    re-check 2, note 3) or is gone."""
    try:
        doc = _look(ctx, run)
    except (state.Broken, OSError):
        doc = None
    return _title(loaded, doc["action"]) if doc is not None else run


def boot(ctx):
    """zeus-root boot, once at every boot. First, without lib/lock, every wait gets its timer started again by its
    file name, so a tick comes whatever this boot finds: root's own files broken, the lock held elsewhere (review S3),
    a wait that says final (its tick finishes it), or a reach file that does not read back (its own tick fails, the
    others put back). Then, under lib/lock, with root's files loaded again (they may have broken while the timers
    started; review re-check M1): leftovers in work/ to quarantine (their nonce spent); every wait whose file says
    final is finished; every wait whose deadline passed is put back at once ("no check-in, after a restart": no
    check-in could be trusted across the restart, and no game runs this early); any other wait gets its `waiting`
    result again (/run is empty after a restart), so the phone can still check in. Root's own files broken: no put-back
    runs, the ticks put back once they are fixed. Returns the exit code: 1 when the lock was held elsewhere or root's
    files are broken; raises state.Broken on a reach file that does not read back."""
    from . import runner
    early, _ = runner.load_or_problem(ctx)          # only for the titles of watcher-failed lines
    each = _Each()                                  # the put-backs come although a line cannot be written
    for run in _names(ctx):
        if not _timer(ctx, "start", run):
            each(logs.attention, ctx, "watcher-failed", "The reach check's timer for %s did not start again after a "
                           "restart; it is put back at the next start unless your phone checks in"
                           % _title_of(ctx, early, run), run)
    with _locked_or_none(ctx) as held:
        if not held:
            return 1
        loaded, problem = runner.load_or_problem(ctx, False)
        each(runner.leftovers, ctx, loaded)
        if problem is not None:
            logs.attention(ctx, "file-rules", "Root's own files break the ownership or mode rules (%s); nothing runs "
                           "until they are fixed" % problem, None)
            return 1
        each(_sweep, ctx, loaded)
        docs = each(waiting, ctx)
        for path, doc in _readable(ctx) if docs is None else docs:
            if doc["final"] is None:
                doc = _adopt(ctx, doc)
            if doc["final"] is not None or doc["undone"] is not None or doc["armed"] or _passed(ctx, doc):
                each(_handle, ctx, path, doc, loaded, True)
            else:                         # results/ is empty after a restart: without this no phone could check in
                each(_say_waiting, ctx, doc)
        each.end()
    return 0
