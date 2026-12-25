"""The gate's six calls (contract §8c). Each gets a caller whose device and login were checked, and a parsed body.

None of them runs anything or decides whether a signature is good. `finish` and `reach` write one record for root;
`enrol` writes one submission for `zeus-root enroll`; the others only read what root wrote.
"""
import os
import re
import stat

from datetime import datetime
from zeus_root import canon, config, games, logs, state

from . import inbox, store
from .refusal import Refused

TIMEOUT_MS = 60000
HISTORY_LINES = 10
HISTORY_READ = 512 * 1024      # of each month's log, from its end
CHUNK = 64 * 1024              # a log is read backwards in pieces of this size
LOG_READ = 256 * 1024          # of one run's log
STEPS_MAX, STEP_CHARS = 50, 200
WINDOW_FILE = "enrol-window.json"
WINDOW_MAX_S = 600
ENROL_KEYS_MAX = 20
_STEP = re.compile(rb"ZEUS_STEP=([0-9]{1,3})/([0-9]{1,3}) (.+)")
_CODE = re.compile(r"[0-9]{6}")
_LABEL = re.compile(r"[^\x00-\x1f\x7f-\x9f]{1,40}")

_STR, _OPT = str, (str, type(None))
_FINISH = {"nonce": _STR, "credentialId": _STR, "clientDataJSON": _STR, "authenticatorData": _STR, "signature": _STR,
           "userHandle": _OPT}
_ENROL = {"sitting": _STR, "code": _STR, "label": _STR, "keys": list}
_ENROL_KEY = {"action": _STR, "credentialId": _STR, "publicKey": _STR, "alg": int, "clientDataJSON": _STR,
              "authenticatorData": _STR}
_WINDOW = {"sitting": _STR, "until": int, "actions": list}
_WINDOW_ACTION = {"action": _STR, "userId": _STR}
# call -> the exact key sets it takes (5e)
SHAPES = {"begin": ({"action": _STR}, {"action": _STR, "params": dict}), "finish": (_FINISH,),
          "result": ({}, {"run": _STR}), "reach": ({"nonce": _STR},), "history": ({},), "enrol": ({}, _ENROL)}


def parse(call, data):
    """5e: one JSON object with exactly the keys this call expects, no repeated and no extra key."""
    try:
        obj = canon.strict_loads(data)
        for shape in SHAPES[call]:
            if isinstance(obj, dict) and set(obj) == set(shape):
                return canon.require(obj, shape)
    except canon.Malformed:
        pass
    raise Refused("body")


def keys_of(ctx):
    """The rows of keys.json, checked for their shape only: root's own loader also loads each public key, and with it
    `cryptography`, which has no place in the part that talks to the web."""
    try:
        doc = canon.strict_loads((ctx.etc / "keys.json").read_bytes())
        canon.require(doc, {"keys": list})
        for k in doc["keys"]:
            canon.require(k, config.KEY_SCHEMA)
            if k["ref"] != canon.key_ref(canon.b64u_decode(k["credentialId"])):
                raise canon.Malformed("ref")
    except (OSError, canon.Malformed):
        raise Refused("files") from None
    return doc["keys"]


def _b64u(*values):
    try:
        for v in values:
            canon.b64u_decode(v)
    except canon.Malformed:
        raise Refused("body") from None


class Calls:
    def __init__(self, ctx, memory, cfg):
        self.ctx, self.memory, self.cfg = ctx, memory, cfg

    # --- begin ------------------------------------------------------------------------------------------------------
    def begin(self, caller, body):
        ctx, name, params = self.ctx, body["action"], body.get("params", {})
        with self.memory.change() as doc:               # 5h: noted whatever comes of the try
            if not store.count_begin(doc, caller, ctx.now()):
                raise Refused("rate")
        try:
            actions, list_sha = config.load_actions(ctx)
        except (config.ListInvalid, OSError):
            raise Refused("files") from None
        mine = [k for k in keys_of(ctx) if k["node_id"] == caller.node_id and k["revoked"] is None]
        if name == canon.CHECK_KEY:
            if set(params) != {"key"}:
                raise Refused("body")
            offered = [k for k in mine if k["ref"] == params["key"]]
        else:
            if params:
                raise Refused("body")
            entry = actions.get(name)
            if entry is None:
                raise Refused("action")
            if entry.game_check and games.running(ctx, self.cfg.games) is not None:
                raise Refused("game")
            offered = [k for k in mine if k["action"] == name]
        if not offered:                # an empty list would tell the phone: any passkey of this host will do
            raise Refused("key")
        nonce = canon.b64u_encode(os.urandom(32))
        with self.memory.change() as doc:
            now = ctx.now()
            exp = store.next_exp(doc, caller.node_id, now)
            if exp is None:
                raise Refused("rate")
            doc["issued"][nonce] = {"action": name, "params": params, "list": list_sha, "exp": exp,
                                    "login": caller.login, "node_id": caller.node_id,
                                    "offered": [k["ref"] for k in offered], "run": None, "at": now, "reach": None}
        challenge = canon.challenge(name, params, list_sha, nonce, exp, self.cfg.origin)
        return {"nonce": nonce, "exp": exp, "list": list_sha, "origin": self.cfg.origin,
                "challenge": canon.b64u_encode(challenge), "rpId": self.cfg.rp_id,
                "allowCredentials": [{"type": "public-key", "id": k["credentialId"]} for k in offered],
                "userVerification": "required", "timeout": TIMEOUT_MS}

    # --- finish -----------------------------------------------------------------------------------------------------
    def finish(self, caller, body):
        """One record for a nonce this gate issued to this login and device. The record is handed over first and noted
        second: a kill in between makes a resend hand it over again at worst, and root answers a nonce only once. When it
        cannot be noted (a full disk), the page still gets its run: root has the record."""
        nonce, handle = body["nonce"], body["userHandle"]
        _b64u(body["credentialId"], body["clientDataJSON"], body["authenticatorData"], body["signature"],
              *([] if handle is None else [handle]))
        ref, run = canon.key_ref(canon.b64u_decode(body["credentialId"])), None
        try:
            return self._finish(caller, body, nonce, ref)
        except OSError:
            run = canon.run_id(nonce) if canon.valid_nonce(nonce) else None
            if run is None or not os.path.lexists(self.ctx.run / "inbox" / ("run-" + run)) and self._result(run) is None:
                raise
        return {"run": run}

    def _finish(self, caller, body, nonce, ref):
        with self.memory.change() as doc:
            x = doc["issued"].get(nonce)
            if x is None or (x["login"], x["node_id"]) != (caller.login, caller.node_id):
                raise Refused("nonce")
            if x["run"] is not None:
                return {"run": x["run"]}
            run = canon.run_id(nonce)
            if self._result(run) is None:              # else root has it, and only the note was lost
                if not self.ctx.now() < x["exp"]:
                    raise Refused("expired")
                if ref not in x["offered"]:
                    raise Refused("credential")
                record = {"type": "check-key" if x["action"] == canon.CHECK_KEY else "run", "action": x["action"],
                          "params": x["params"], "list": x["list"], "nonce": nonce, "exp": x["exp"],
                          "seen": caller.seen()}
                record.update({k: body[k] for k in _FINISH if k != "nonce"})
                inbox.put(self.ctx.run / "inbox", "run-" + run, record)
            x["run"], x["at"] = run, self.ctx.now()
        return {"run": run}

    # --- result and reach -------------------------------------------------------------------------------------------
    def _result(self, run):
        """Root's result of a run, or None while there is none."""
        try:
            return logs.read_result(self.ctx, run)
        except (state.Broken, OSError):
            raise Refused("files") from None

    def _mine(self, doc, caller, run):
        for x in doc["issued"].values():
            if x["run"] == run and (x["login"], x["node_id"]) == (caller.login, caller.node_id):
                return x
        raise Refused("run")

    def _answer(self, run):
        res = self._result(run) if run is not None else None
        out = dict(dict.fromkeys(logs.RESULT_KEYS), run=run) if res is None else dict(res)
        out["steps"] = self._steps(run) if run is not None else []
        return out

    def _steps(self, run):
        """The ZEUS_STEP= lines of the run's log, as [number, of, sentence]."""
        try:
            with open(self.ctx.log / ("run-%s.log" % run), "rb") as f:
                data = f.read(LOG_READ)
        except OSError:
            return []
        steps = []
        for line in data.split(b"\n"):
            m = _STEP.fullmatch(line.rstrip(b"\r"))
            if m:
                steps.append([int(m.group(1)), int(m.group(2)), m.group(3).decode("utf-8", "replace")[:STEP_CHARS]])
        return steps[-STEPS_MAX:]

    def result(self, caller, body):
        doc = self.memory.read()
        if "run" in body:
            self._mine(doc, caller, body["run"])
            return self._answer(body["run"])
        mine = [x for x in doc["issued"].values()
                if x["run"] is not None and (x["login"], x["node_id"]) == (caller.login, caller.node_id)]
        for x in sorted(mine, key=lambda x: x["at"], reverse=True):
            res = self._result(x["run"])
            if res is not None and res["state"] == "waiting":
                return self._answer(x["run"])
        return self._answer(None)

    def reach(self, caller, body):
        """A check-in, only while root's result says the run waits for one. It takes the nonce, which only the page that
        started the try, this gate and root know; the run id is a file name anybody on the server can read. The page
        asks again and again; one record in 30 s is enough, because root answers a record it could not take within
        that time."""
        try:
            run = canon.run_id(body["nonce"])
        except canon.Malformed:
            raise Refused("run") from None
        with self.memory.change() as doc:
            x = self._mine(doc, caller, run)
            res, now = self._result(run), self.ctx.now()
            if res is not None and res["state"] == "waiting" and not (
                    x["reach"] is not None and 0 <= now - x["reach"] < store.REACH_AGAIN_S):
                inbox.put(self.ctx.run / "inbox", "reach-" + run, {"type": "reach", "run": run,
                                                                   "seen": caller.seen()})
                x["reach"] = now
        return self._answer(run)

    # --- history ----------------------------------------------------------------------------------------------------
    def history(self, caller, body):
        """The last 10 runs of root's log and the last 10 refusals, in the log's order: when, what, how it ended, which
        key by its label. No ids. Refusals are counted apart, so that they cannot push a run out of sight."""
        try:
            actions = config.load_actions(self.ctx)[0]
            titles = {a.id: a.title for a in actions.values()}
        except (config.ListInvalid, OSError):
            raise Refused("files") from None
        lines = []
        try:
            for path in sorted((p for p in self.ctx.log.iterdir() if logs.RUN_FILE_RE.fullmatch(p.name)),
                               key=lambda p: p.name, reverse=True):
                lines = _last_lines(path) + lines
                if sum(1 for x in lines if x.get("outcome") != "refused") >= HISTORY_LINES:
                    break
        except OSError:
            raise Refused("files") from None
        out, left = [], {True: HISTORY_LINES, False: HISTORY_LINES}
        for x in reversed(lines):
            refused = x.get("outcome") == "refused"
            if not left[refused]:
                continue
            left[refused] -= 1
            key = x.get("key") if isinstance(x.get("key"), dict) else {}
            row = {k: x.get(k) for k in ("t", "run", "action", "outcome", "reason", "reach")}
            row = {k: v if isinstance(v, str) else None for k, v in dict(row, label=key.get("label")).items()}
            # a failed change whose own undo failed too: the setting is not what it was
            out.append(dict(row, title=titles.get(row["action"]), undo="failed" if x.get("undo_ok") is False else None))
        return {"lines": out[::-1], "unsolved": self._unsolved(actions)}

    def _unsolved(self, actions):
        """The ids of the changes that could not be put back and that nothing has set right since, however long ago and however
        many other runs followed. What sets it right: a run of the pair that ended well, or that was put back, by its own undo
        or a later one. Root writes a run's result before its line, and on a full disk only the result: the later one counts."""
        pairs = {frozenset((a.id, a.undo)) for a in actions.values() if a.undo is not None}
        last = {}                                          # pair -> (when, the action when it is unsolved, else None)

        def verdict(x):
            if x.get("reach") == "undo-failed" or x.get("undo_ok") is False:
                return x["action"]
            good = x.get("undo_ok") is True or x.get("reach") == "undone" or \
                (x["outcome"] if "outcome" in x else x.get("state")) in ("done", "undone")
            return None if good else False                 # False: it says nothing about the setting

        def note(x, when):
            pair = next((p for p in pairs if x.get("action") in p), None) if isinstance(x.get("action"), str) else None
            said = verdict(x) if pair is not None else False
            if said is not False and (pair not in last or when > last[pair][0]):
                last[pair] = (when, said)
        try:
            names = [b'"%s"' % a.encode() for p in pairs for a in p]
            for path in sorted((p for p in self.ctx.log.iterdir() if logs.RUN_FILE_RE.fullmatch(p.name)), key=lambda p: p.name,
                               reverse=True):
                for raw in _backwards(path):
                    if len(last) == len(pairs):
                        break
                    if any(n in raw for n in names):
                        x = _object(raw)
                        if x.get("action") not in {a for p in last for a in p}:        # in a log the last line counts, not its time
                            note(x, _seconds(x.get("t")))
            for path in (self.ctx.run / "results").iterdir():
                res = self._result(path.stem) if logs.RUN_RE.fullmatch(path.stem) and path.suffix == ".json" else None
                if res is not None:
                    note(res, _seconds(res["updated"]))
        except FileNotFoundError:
            pass                                           # a result that went meanwhile, or no folder yet
        except OSError:
            raise Refused("files") from None
        return [a for _, a in sorted((v for v in last.values() if v[1] is not None), reverse=True)]

    # --- enrol ------------------------------------------------------------------------------------------------------
    def window(self):
        """The registration window `zeus-root enroll` opened (contract §8c), or None. Only a file of root's counts,
        in root's own folder, that nobody else can write."""
        path = self.ctx.run / WINDOW_FILE
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != self.ctx.root_uid or st.st_mode & 0o022:
                return None
            w = canon.require(canon.strict_loads(os.read(fd, 65536)), _WINDOW)
            for a in w["actions"]:
                canon.require(a, _WINDOW_ACTION)
        except (OSError, canon.Malformed):
            return None
        finally:
            os.close(fd)
        now = self.ctx.now()
        if not canon.valid_nonce(w["sitting"]) or not now < w["until"] <= now + WINDOW_MAX_S:
            return None
        return w

    def enrol(self, caller, body):
        """An empty body asks what to register; a full one is one try. The gate cannot tell a right pairing code from
        a wrong one: root compares it, and the owner answers root's two questions at the PC."""
        w = self.window()
        if w is None:
            raise Refused("window")
        if not body:
            return {"sitting": w["sitting"], "until": w["until"], "rpId": self.cfg.rp_id, "actions": w["actions"],
                    "algs": list(config.ALGS)}
        if body["sitting"] != w["sitting"]:
            raise Refused("window")
        with self.memory.change() as doc:               # every try with the right shape counts, whatever is in it
            if not store.count_enrol(doc, w["sitting"], caller.node_id):
                raise Refused("tries")
        keys, wanted = body["keys"], {a["action"] for a in w["actions"]}
        if not _CODE.fullmatch(body["code"]) or not _LABEL.fullmatch(body["label"]) or not body["label"].strip() \
                or not 1 <= len(keys) <= ENROL_KEYS_MAX:
            raise Refused("body")
        try:
            for k in keys:
                canon.require(k, _ENROL_KEY)
                _b64u(k["credentialId"], k["publicKey"], k["clientDataJSON"], k["authenticatorData"])
                if k["alg"] not in config.ALGS:
                    raise canon.Malformed("alg")
        except canon.Malformed:
            raise Refused("body") from None
        names = [k["action"] for k in keys]
        if len(set(names)) != len(names) or not set(names) <= wanted:
            raise Refused("body")
        record = dict(body, type="enrol", seen=caller.seen())
        inbox.put(self.ctx.run / "enrol", "enrol-" + os.urandom(8).hex(), record)
        return {"sent": True}


def _object(raw):
    try:
        x = canon.strict_loads(raw)
    except canon.Malformed:
        return {}
    return x if isinstance(x, dict) else {}


def _seconds(text):
    try:
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _backwards(path):
    """Every whole line of a log, the last one first, read in pieces, so a long log needs no more memory than a short one."""
    with open(path, "rb") as f:
        at, rest = f.seek(0, os.SEEK_END), b""
        while at > 0:
            n = min(CHUNK, at)
            at -= n
            f.seek(at)
            parts = (f.read(n) + rest).split(b"\n")
            rest = parts[0]
            yield from filter(None, reversed(parts[1:]))
        if rest:
            yield rest


def _last_lines(path):
    """The whole lines in the last HISTORY_READ bytes of a log, as objects; {} for one that is none."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        start = max(0, size - HISTORY_READ)
        f.seek(start)
        data = f.read(HISTORY_READ)
    parts = data.split(b"\n")
    if start:
        parts = parts[1:]                          # the first one may have lost its beginning
    out = []
    for raw in filter(None, parts):
        try:
            x = canon.strict_loads(raw)
        except canon.Malformed:
            x = {}
        out.append(x if isinstance(x, dict) else {})
    return out
