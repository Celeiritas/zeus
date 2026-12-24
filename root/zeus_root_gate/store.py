"""The gate's own memory (/var/lib/zeus-root-gate, its account only): the nonces it issued, whose they are, and how
often each device tried. Root trusts none of it; it keeps the owner's normal path tidy across the gate's idle exits.

One file, state.json, read and written whole under one lock, each time replaced in one rename: a kill leaves the old
state or the new one. It holds key refs, never a key id or a user handle. A file that does not read back is set aside
as state.json.broken and an empty one begins: what is lost is tidiness (a try in flight, the counts), never safety.
"""
import contextlib
import os
import threading

from zeus_root import canon, logs, state

from .refusal import Refused

EXP_S = 170                    # how long a try is good for: root allows 180, so its clock may differ a little
EXP_MAX_S = 180
LATE_S = 600                   # an expired try is remembered this long, only to say so
BEGIN_MAX, BEGIN_SPAN_S = 10, 600
RUN_KEEP_S = 86400             # a finished try is remembered a day, for `result`, `reach` and a late resend
ISSUED_MAX = 500
REACH_AGAIN_S = 30             # root answers a check-in it could not take within this time (its wait for the lock)
ENROL_PER_DEVICE, ENROL_ALL = 5, 15

_NUM = (int, float)
_ISSUED = {"action": str, "params": dict, "list": str, "exp": int, "login": str, "node_id": str, "offered": list,
           "run": (str, type(None)), "at": _NUM, "reach": (int, float, type(None))}
_TOP = {"issued": dict, "begins": dict, "last_exp": dict, "enrol": (dict, type(None))}
_ENROL = {"sitting": str, "devices": dict, "all": int}


def _empty():
    return {"issued": {}, "begins": {}, "last_exp": {}, "enrol": None}


def _check(doc):
    canon.require(doc, _TOP)
    for nonce, x in doc["issued"].items():
        canon.require(x, _ISSUED)
        if not canon.valid_nonce(nonce) or not all(isinstance(r, str) and canon.REF_RE.fullmatch(r)
                                                   for r in x["offered"]):
            raise canon.Malformed("issued")
        if x["run"] is not None and not logs.RUN_RE.fullmatch(x["run"]):
            raise canon.Malformed("run")
    for times in doc["begins"].values():
        if not isinstance(times, list) or not all(type(t) in _NUM for t in times):
            raise canon.Malformed("begins")
    if not all(type(e) is int for e in doc["last_exp"].values()):
        raise canon.Malformed("last_exp")
    if doc["enrol"] is not None:
        canon.require(doc["enrol"], _ENROL)
        if not all(type(n) is int for n in doc["enrol"]["devices"].values()):
            raise canon.Malformed("enrol")
    return doc


class Store:
    def __init__(self, folder, now, say=lambda text: None):
        self.path, self.now, self.say = folder / "state.json", now, say
        self._lock = threading.Lock()

    def _load(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _empty()
        try:
            return _check(canon.strict_loads(raw))
        except canon.Malformed:
            os.replace(self.path, self.path.with_name("state.json.broken"))
            self.say("the state file did not read back; it is set aside as state.json.broken")
            return _empty()

    @contextlib.contextmanager
    def change(self):
        """The state as a dict, pruned; written back, when it changed, once the block ends or refuses. A refusal
        writes too, so a time left in the future by a clock that was set back is noted as now, once."""
        with self._lock:
            doc = self._load()
            before = canon.canonical(doc)
            _prune(doc, self.now())
            try:
                yield doc
            except Refused:
                self._save(doc, before)
                raise
            self._save(doc, before)

    def _save(self, doc, before):
        data = canon.canonical(doc)
        if data != before:
            state.write_file(self.path, data + b"\n", 0o600)

    def read(self):
        with self._lock:
            return self._load()


def _prune(doc, now):
    """Forget what no longer matters. A time later than now (the clock was set back) counts as now."""
    for x in doc["issued"].values():
        x["at"] = min(x["at"], now)
    keep = {n: x for n, x in doc["issued"].items()
            if (now - x["at"] < RUN_KEEP_S if x["run"] is not None else now - LATE_S < x["exp"] <= now + EXP_MAX_S)}
    if len(keep) > ISSUED_MAX:
        keep = dict(sorted(keep.items(), key=lambda nx: nx[1]["at"])[-ISSUED_MAX:])
    doc["issued"] = keep
    begins = {k: [min(t, now) for t in ts if now - min(t, now) < BEGIN_SPAN_S] for k, ts in doc["begins"].items()}
    doc["begins"] = {k: ts for k, ts in begins.items() if ts}
    doc["last_exp"] = {k: e for k, e in doc["last_exp"].items() if now < e <= now + EXP_MAX_S}


def device_key(caller):
    return caller.node_id + " " + caller.login          # neither can hold a space


def count_begin(doc, caller, now):
    """False when this login and device already tried BEGIN_MAX times within BEGIN_SPAN_S; else the try is noted."""
    times = doc["begins"].setdefault(device_key(caller), [])
    if len(times) >= BEGIN_MAX:
        return False
    times.append(now)
    return True


def next_exp(doc, node_id, now):
    """The expiry for a new try: 170 s ahead, and always later than the last one this device got (root refuses the
    older of two tries signed with one key, so two presses within a second must not share an expiry). None when that
    would pass root's 180 s."""
    exp = int(now) + EXP_S
    last = doc["last_exp"].get(node_id)
    if last is not None and last >= exp:
        exp = last + 1
    if exp > now + EXP_MAX_S:
        return None
    doc["last_exp"][node_id] = exp
    return exp


def count_enrol(doc, sitting, node_id):
    """One registration try in this sitting: False when the device had its 5 or all devices their 15."""
    e = doc["enrol"]
    if e is None or e["sitting"] != sitting:
        e = doc["enrol"] = {"sitting": sitting, "devices": {}, "all": 0}
    if e["all"] >= ENROL_ALL or e["devices"].get(node_id, 0) >= ENROL_PER_DEVICE:
        return False
    e["all"] += 1
    e["devices"][node_id] = e["devices"].get(node_id, 0) + 1
    return True
