"""The queue (docs/design.md §3): turn Hermes's deploy-request messages in requests/ into records in queue/, and keep
their states. Every file leaves requests/ whatever happens, or zeus-queue.path would fire forever. A message is only a
hint: Zeus fetches main of the allowlisted url himself and checks the commit is on it before the record can be shown
as approvable. Nothing here runs a command from a message; git runs with hooks off and prompts off."""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from zeus import config, init

MESSAGE_TYPE = "deploy-request"
SHA = re.compile(r"^[0-9a-f]{40}$")
PENDING = "pending"
WAITING = ("pending", "held")      # held: approved by the owner, Janus failed to answer; approvable again
RUNNING = ("approved", "deploying")
START_S = 120                      # after the yes, a deploy-run may take this long to start and take its lock
# Terminal states live in queue/.done/ (never deleted); waiting and running records sit in queue/ itself.
DONE = ("refused", "superseded", "expired", "declined", "deployed", "failed", "rolled-back")
# The life of a request: which state may follow which. Every change of a record that exists goes through Store.advance(),
# so what ended stays ended, one yes is one deploy, and a no wins until the deploy begins.
_WAITS = ("pending", "held", "approved", "declined", "refused", "superseded", "expired")
NEXT = {"pending": _WAITS, "held": _WAITS, "approved": ("deploying", "declined"),
        "deploying": ("deployed", "failed", "rolled-back")}
CUT_OFF = "the deploy was cut off before it ended"
MESSAGE_MAX = 64 * 1024
NAME_MAX = 60                      # of the repository's name in an id
STAGED_ONLY = ("%s is a staged-pack repository: its deploys come only from a pack staged on the server and "
               "`zeus stage-request` (docs/design.md §15); nothing was fetched")
INSTALLED = "already installed"
GIT_TIMEOUT = 120


def now_local():
    return datetime.now().astimezone()


def stamp(t):
    return t.isoformat(timespec="seconds")


def parse_time(text):
    """An ISO time with offset, or None. A time without offset is taken as local."""
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.astimezone()


# ---- locks -----------------------------------------------------------------------------------------------------------
class Lock:
    """An exclusive lock on a file; whoever comes second waits. The system lets go of it when its process ends, however
    that ends."""
    def __init__(self, path):
        self.path, self.f = Path(path), None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a+")
        try:
            import fcntl
            fcntl.flock(self.f.fileno(), fcntl.LOCK_EX)
        except ImportError:                              # a Windows PC running the tests
            import msvcrt
            while True:
                try:
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.2)
        return self

    def __exit__(self, *exc):
        self.f.close()


def lock_held(path):
    """Does somebody hold that Lock now? Looks without waiting; plugin/plugin.py has the same few lines."""
    try:
        f = open(path, "rb")
    except OSError:
        return False
    with f:
        try:
            try:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except ImportError:
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            return True
    return False


# ---- the store -------------------------------------------------------------------------------------------------------
class Moved(Exception):
    """The record is not any more in a state that allows the change; .state is the one it has now."""
    def __init__(self, state):
        super().__init__("it is %s now" % state)
        self.state = state


class Store:
    """queue/<id>.json (waiting or running) and queue/.done/<id>.json (terminal) under the data folder."""
    def __init__(self, data=None):
        self.data = Path(data) if data else init.data_path()
        self.requests = self.data / "requests"
        self.queue = self.data / "queue"
        self.done = self.queue / ".done"
        self.mirrors = self.data / "mirrors"

    def lock(self):
        """Held from the check to the write, for every change of a waiting or running record. Never over a fetch, a typed
        yes or Janus: the queue would stop for as long as they take. It does not nest."""
        return Lock(self.data / "queue.lock")

    def run_lock(self, id):
        """The lock a deploy-run holds for as long as it lives, from before it waits for its turn: the sign of life of
        this one run, whatever other repositories do meanwhile."""
        return self.data / "runs" / (id + ".lock")

    def make_folders(self):
        for p in (self.requests, self.queue, self.done, self.mirrors):
            p.mkdir(parents=True, exist_ok=True)

    def write(self, rec):
        """Write a record where its state says it lives, atomically, and remove it from the other folder. For a new record;
        one that exists changes through advance() or note(). A kill between the two steps leaves both files: the one in
        .done/ counts, here and on the Throne."""
        here, there = (self.done, self.queue) if rec["state"] in DONE else (self.queue, self.done)
        tmp = here / (rec["id"] + ".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, here / (rec["id"] + ".json"))
        try:
            (there / (rec["id"] + ".json")).unlink()
        except FileNotFoundError:
            pass
        return rec

    def read(self, id):
        for folder in (self.done, self.queue):
            p = folder / (id + ".json")
            if p.is_file():
                return json.loads(p.read_text(encoding="utf-8"))
        return None

    def check(self, id, to):
        """Raises Moved unless the record, as it is on disk now, may become `to`. Call it with the lock held."""
        state = (self.read(id) or {}).get("state")
        if to not in NEXT.get(state, ()):
            raise Moved(state)

    def advance(self, rec):
        """Write your copy of a record with its new state, if the one on disk may still change that way (else Moved).
        Call it with the lock held."""
        self.check(rec["id"], rec["state"])
        return self.write(rec)

    def note(self, rec):
        """Write your copy with something added and the state unchanged; nothing when the record has moved on."""
        with self.lock():
            if (self.read(rec["id"]) or {}).get("state") == rec["state"]:
                self.write(rec)

    def pending(self, states=("pending",)):
        """The records in queue/ in those states, newest first (by id, which starts with the time). WAITING adds held
        ones (Janus could not answer): they still expire, still count as a duplicate and are still superseded."""
        recs = []
        for p in sorted(self.queue.glob("*.json"), reverse=True):
            if p.name.startswith("ask-"):       # the decision inbox's records (zeus/asks.py) share the folder
                continue
            if (self.done / p.name).exists():   # it ended; a kill kept this older copy (write())
                continue
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):       # gone since the listing (a deploy just ended), or broken
                continue
            if rec.get("state") in states:
                recs.append(rec)
        return recs

    def runs(self, now=None):
        """(running, cut off): the approved and deploying records, newest first. A deploy-run holds its own lock
        (run_lock) for as long as it lives, so once the start is over, a record without it belongs to a run that a reboot
        or a kill ended. Those come back as failed, with the reason; the record itself is not changed. The Throne goes by
        the same rule (plugin/plugin.py, run_ended())."""
        now = now or now_local()
        running, cut = [], []
        for rec in self.pending(RUNNING):
            why = run_ended(rec, now, lock_held(self.run_lock(rec["id"])))
            if why is None:
                running.append(rec)
                continue
            seen = self.read(rec["id"]) or rec
            if seen["state"] == rec["state"]:
                cut.append(dict(rec, state="failed", reason=why))
            elif seen["state"] in RUNNING:      # it went on between the two looks, so it lives
                running.append(seen)
        return running, cut

    def history(self):
        """Everything in .done/, newest first."""
        recs = []
        for p in sorted(self.done.glob("*.json"), reverse=True):
            try:
                recs.append(json.loads(p.read_text(encoding="utf-8")))
            except ValueError:
                continue
        return recs

    def deployed(self, repo_key):
        """state/<repo>.json (written by the deploy, 0.3), or None before the first deploy. Its shape is checked here and
        nowhere else: an entry Zeus would not write (no commit, a version that is not text) counts as none."""
        p = self.data / "state" / (repo_key.replace("/", "--") + ".json")
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(doc, dict):
            return None
        history = doc.get("history") if isinstance(doc.get("history"), list) else []
        return dict(doc, deployed=_entry(doc.get("deployed")), previous=_entry(doc.get("previous")),
                    history=[h for h in history if _entry(h)])

    def new_id(self, name, sha7, t):
        name = re.sub(r"[^A-Za-z0-9._-]", "", name)[:NAME_MAX] or "request"        # it becomes a file name
        base = "%s-%s-%s" % (t.strftime("%Y%m%d-%H%M%S"), name, sha7)
        id, n = base, 1
        while (self.queue / (id + ".json")).exists() or (self.done / (id + ".json")).exists():
            n += 1
            id = "%s-%d" % (base, n)
        return id


def _entry(e):
    """One entry of state/<repo>.json when it has the shape Zeus writes, else None."""
    good = isinstance(e, dict) and isinstance(e.get("sha"), str) and SHA.match(e["sha"]) \
        and (e.get("version") is None or isinstance(e["version"], str))
    return e if good else None


def run_ended(rec, now, held):
    """Why an approved or deploying record is not running any more, or None while it is. held: its deploy-run has its lock."""
    run = rec.get("deploy") if isinstance(rec.get("deploy"), dict) else {}
    if run.get("started") is False:
        return "approved, but the deploy did not start: %s" % run.get("error")
    approval = rec.get("approval") if isinstance(rec.get("approval"), dict) else {}
    began = parse_time(run.get("run_started") or run.get("at") or approval.get("at"))
    if held or (began and abs(now - began) < timedelta(seconds=START_S)):      # abs: a clock set back is no sign of life
        return None
    return CUT_OFF if rec["state"] == "deploying" else "approved, but the deploy never ran"


# ---- git, the one place it is called -------------------------------------------------------------------------------
def git(args, cwd=None, env=None, timeout=GIT_TIMEOUT):
    """Run git with hooks and prompts off. Returns (exit code, stdout, stderr). Tests replace this to count fetches."""
    full = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    full.update(env or {})
    try:
        r = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, env=full, capture_output=True,
                           text=True, timeout=timeout)
    except OSError as e:
        return 127, "", "git: %s" % e
    except subprocess.TimeoutExpired:
        return 124, "", "git %s: no answer in %d s" % (args[0], timeout)
    return r.returncode, r.stdout, r.stderr


def git_env(repo):
    """The environment for a fetch: the repo's own read-only key for a private repository, nothing else."""
    if repo.private and repo.deploy_key:
        return {"GIT_SSH_COMMAND": "ssh -i %s -o IdentitiesOnly=yes -o BatchMode=yes" % repo.deploy_key}
    return {}


class Fetch:
    """One fetch of main of an allowlisted repository, into its clone if there is one, else into Zeus's bare mirror."""
    def __init__(self, store, repo):
        self.store, self.repo = store, repo
        self.where = None
        self.error = None

    def place(self):
        """The clone at path when it is a git repository already, else the mirror (made on first use)."""
        path = self.repo.path
        if path and (path / ".git").exists():
            return path
        mirror = self.store.mirrors / (self.repo.key + ".git")
        if not (mirror / "HEAD").exists():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            code, out, err = git(["init", "-q", "--bare", str(mirror)])
            if code != 0:
                raise RuntimeError("cannot make the mirror %s: %s" % (config.short(mirror), err.strip()))
        return mirror

    def run(self):
        """git fetch <url> main into refs/remotes/origin/main. The url is the allowlist's, never the clone's or the
        message's. Returns True when main is fetched."""
        try:
            self.where = self.place()
        except RuntimeError as e:
            self.error = str(e)
            return False
        code, out, err = git(["fetch", "--quiet", "--no-tags", self.repo.url,
                              "+refs/heads/%s:refs/remotes/origin/%s" % (config.BRANCH, config.BRANCH)],
                             cwd=self.where, env=git_env(self.repo))
        if code != 0:
            self.error = "could not fetch %s of %s: %s" % (config.BRANCH, self.repo.url, (err.strip() or "git exit %d" % code))
            return False
        return True

    def on_main(self, sha):
        """Zeus's own check: is the commit an ancestor of (or equal to) origin/main?"""
        code, out, err = git(["merge-base", "--is-ancestor", sha, "origin/" + config.BRANCH], cwd=self.where)
        return code == 0

    def older(self, sha, other):
        """Is sha an earlier commit on the way to other?"""
        return sha != other and git(["merge-base", "--is-ancestor", sha, other], cwd=self.where)[0] == 0

    def changed(self, previous, sha):
        """(files, paths) changed between previous and sha; previous..sha when previous is known, else the commit's own
        change. None when git cannot say."""
        base = previous if previous and git(["cat-file", "-e", previous + "^{commit}"], cwd=self.where)[0] == 0 else sha + "^"
        code, out, err = git(["diff", "--name-only", base, sha], cwd=self.where)
        if code != 0:
            code, out, err = git(["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha], cwd=self.where)
            if code != 0:
                return None, []
        paths = [p for p in out.splitlines() if p.strip()]
        return len(paths), paths


# ---- messages to records -------------------------------------------------------------------------------------------
def read_message(path):
    """The message as a dict, or a sentence saying why it cannot be used."""
    try:
        if path.stat().st_size > MESSAGE_MAX:
            return None, "the file is larger than %d KB; a deploy-request is a few hundred bytes" % (MESSAGE_MAX // 1024)
        doc = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        return None, "cannot read it (%s)" % e.strerror
    except ValueError as e:
        return None, "not valid JSON (%s)" % e
    if not isinstance(doc, dict):
        return None, "not a JSON object"
    if doc.get("type") != MESSAGE_TYPE:
        return None, "not a %s message (type is %r)" % (MESSAGE_TYPE, doc.get("type"))
    return doc, None


def field_errors(msg):
    """What is wrong with the message's fields, in plain words (empty when nothing)."""
    bad = []
    if not isinstance(msg.get("repo"), str) or not config.REPO_KEY.match(msg.get("repo") or ""):
        bad.append("repo must be owner/name")
    if not isinstance(msg.get("sha"), str) or not SHA.match(msg["sha"]):
        bad.append("sha must be 40 hex characters")
    if msg.get("previous") is not None and (not isinstance(msg["previous"], str) or not SHA.match(msg["previous"])):
        bad.append("previous must be 40 hex characters or null")
    for k in ("subject", "version", "checks"):
        if msg.get(k) is not None and not isinstance(msg[k], str):
            bad.append("%s must be text" % k)
    if msg.get("changelog") is not None and not (isinstance(msg["changelog"], list)
                                                 and all(isinstance(l, str) for l in msg["changelog"])):
        bad.append("changelog must be a list of lines")
    return bad


def process(store, cfg, now=None, out=None):
    """One run of the queue: every file in requests/ becomes a record (pending, or refused with the reason) and leaves
    requests/. cfg may be None when repos.json is broken: then every request is refused, so the folder still empties.
    Returns the records written, in order."""
    now = now or now_local()
    out = out or (lambda s: None)
    store.make_folders()
    written = []
    for path in sorted(store.requests.iterdir()):
        if not path.is_file():
            continue
        try:
            rec = one(store, cfg, path, now, out)
        except Exception as e:                  # whatever one message does, the ones behind it get their turn
            why = "%s: it cannot be kept as a record (%s)" % (ascii(path.name)[1:-1], type(e).__name__)
            try:
                rec = store.write(_record(store.new_id("request", "nosha", now), None, now, cfg, state="refused", reason=why))
            except Exception as again:          # not the message's fault (a full disk): keep it for the next run
                out("warning: %s; it stays in requests/ (%s)" % (why, again))
                continue
        written.append(rec)
        try:
            path.unlink()
        except OSError as e:
            out("warning: %s stays in requests/ (%s); zeus-queue.path will fire again" % (path.name, e.strerror))
        out(line(rec))
    with store.lock():
        expire(store, now, out)
    return written


def one(store, cfg, path, now, out=None):
    """One request file to one record. Refusals are records too, so the History shows what arrived and why it stopped."""
    msg, why = read_message(path)
    name = re.sub(r"[^A-Za-z0-9._-]", "", path.stem.split("-")[0]) or "request"
    if msg is None:
        return store.write(_record(store.new_id(name, "nosha", now), None, now, cfg, state="refused",
                                   reason="%s: %s" % (path.name, why)))
    return admit(store, cfg, msg, now, name, out=out)


class NotNow(Exception):
    """`zeus request --again` cannot ask now; the message says why. No record is made."""


def refusal(store, cfg, msg, now, again=False, out=None):
    """The one decision whether a message may ask: (why not, which repeat it is), or (None, None) when it may. Field
    check, allowlist, then what the queue and state/ say at this moment, so call it with the store's lock held."""
    from zeus import deploy                     # deploy imports this module
    bad = field_errors(msg)
    if bad:
        return "; ".join(bad), None
    if cfg is None:
        return "repos.json has errors; run `zeus check-config`. Nothing was fetched.", None
    key, sha = msg["repo"], msg["sha"]
    repo = cfg.repos.get(key)
    if repo is None:
        return "%s is not in repos.json; nothing was fetched" % key, None
    if repo.staged:
        return STAGED_ONLY % key, None
    expire(store, now, out)                     # an expired request waits for nothing, so it is no duplicate either
    waiting = [r for r in store.pending(WAITING) if r["repo"] == key]
    if again:
        check_again(store, key, sha, waiting, now)
    for older in waiting:
        if older["sha"] == sha:
            return "already waiting as %s" % older["id"], "waiting"
    for run in store.runs(now)[0]:
        if run["repo"] == key and run["sha"] == sha:
            return "already deploying as %s" % run["id"], "deploying"
    if not again and deploy.installed(store, repo, sha):
        return INSTALLED, "installed"
    return None, None


def check_again(store, key, sha, waiting, now):
    """Raises NotNow when a card for the commit deployed last would replace, or later undo, something newer."""
    name = key.split("/")[-1]
    for rec in waiting:
        if rec["sha"] != sha:
            raise NotNow("%s %s is waiting for your yes; answer that first." % (name, rec["version"] or rec["sha"][:7]))
    for rec in store.runs(now)[0]:
        if rec["repo"] == key:
            raise NotNow("Zeus is deploying %s %s now; ask again when that is done." % (name, rec["version"] or rec["sha"][:7]))
    if ((store.deployed(key) or {}).get("deployed") or {}).get("sha") != sha:
        raise NotNow("Zeus deployed another commit of %s meanwhile; ask again." % name)


def admit(store, cfg, msg, now, name="request", again=False, out=None):
    """One message (from a file, or made by `zeus request`) to one record. The decision (refusal()) is made twice: first
    so that a repeat fetches nothing, then once more after the fetch, under the same lock as the write, because the
    queue may have changed meanwhile. Every outcome is a record, except NotNow for `again` (the owner asked for the
    installed commit once more)."""
    sha = msg.get("sha") if isinstance(msg.get("sha"), str) else ""
    name = (msg.get("repo") if isinstance(msg.get("repo"), str) else "").split("/")[-1] or name

    def record(**more):                         # its id is free only while the lock is held
        return _record(store.new_id(name, sha[:7] if SHA.match(sha) else "nosha", now), msg, now, cfg, **more)

    with store.lock():
        why, repeat = refusal(store, cfg, msg, now, again, out)
        if why:
            return store.write(record(state="refused", reason=why, repeat=repeat))
    repo = cfg.repos[msg["repo"]]
    facts, fetch = {}, Fetch(store, repo)
    if not fetch.run():
        why = fetch.error
    else:
        facts["verified"] = {"on_main": fetch.on_main(sha), "at": stamp(now_local())}
        if facts["verified"]["on_main"]:
            facts["files"], paths = fetch.changed(msg.get("previous"), sha)
            facts["rules_changed"] = [p for p in paths if p in repo.rules]
        else:
            why = "commit %s is not on %s of %s" % (sha[:7], config.BRANCH, repo.key)
    with store.lock():
        if not why:
            why, repeat = refusal(store, cfg, msg, now, again, out)
        rec = dict(record(state="refused", reason=why, repeat=repeat) if why else record(), **facts)
        return store.write(rec) if why else place(store, fetch, rec, now)


def place(store, fetch, rec, now):
    """Write a request that passed every check; call it with the lock held. Per repository only the newest commit asks:
    this one takes the place of those that wait, unless it is older than one that waits or is being installed. Then it is
    the one that was replaced. The new record is written first: a crash in between leaves two cards, never none."""
    waiting = [r for r in store.pending(WAITING) if r["repo"] == rec["repo"]]
    running = [r for r in store.runs(now)[0] if r["repo"] == rec["repo"]]
    newer = next((r for r in waiting + running if fetch.older(rec["sha"], r["sha"])), None)
    if newer:
        return store.write(_replaced(rec, newer))
    store.write(rec)
    for r in waiting:
        store.advance(_replaced(r, rec))
    return rec


def _replaced(rec, by):
    return dict(rec, state="superseded", superseded_by={"id": by["id"], "version": by["version"], "sha": by["sha"]},
                reason="replaced by %s" % (by["version"] or by["sha"][:7]))


def _record(rid, msg, now, cfg, state=PENDING, reason=None, repeat=None):
    msg = msg or {}
    text = lambda k: msg.get(k) if isinstance(msg.get(k), str) else None       # a refused message can hold anything
    lines = msg.get("changelog") if isinstance(msg.get("changelog"), list) else []
    seen = parse_time(msg.get("seen")) or now
    hours = cfg.expire_hours if cfg else config.DEFAULTS["expire_hours"]
    rec = {"id": rid, "action": "deploy", "state": state,
           "repo": text("repo"), "sha": text("sha"), "previous": text("previous"),
           "subject": text("subject") or "", "version": text("version") or "", "checks": text("checks") or "none",
           "changelog": [l for l in lines if isinstance(l, str)], "files": None, "rules_changed": [],
           "seen": stamp(seen), "expires": stamp(seen + timedelta(hours=hours)),
           "verified": {"on_main": False, "at": None}, "approval": None, "deploy": None}
    if reason:
        rec["reason"] = reason
    if repeat:
        rec["repeat"] = repeat                  # "installed", "waiting" or "deploying": nothing to ask, nothing wrong
    return rec


def expire(store, now=None, out=None):
    """Waiting records past their expiry become expired (enforced here and at approval time; no timer). Call it with the
    store's lock held."""
    now = now or now_local()
    gone = []
    for rec in store.pending(WAITING):
        t = parse_time(rec.get("expires"))
        if t is not None and now >= t:
            rec["state"] = "expired"
            rec["reason"] = "expired %s" % rec["expires"]
            store.advance(rec)
            gone.append(rec)
            if out:
                out(line(rec))
    return gone


def listing(store, now=None):
    """What needs the owner's yes, for `zeus status`: expiry applied first, then the waiting ones (held too), newest first."""
    with store.lock():
        expire(store, now)
    return store.pending(WAITING)


def line(rec):
    """One line for the terminal: id, state, and the reason or the summary."""
    what = "%s %s" % (rec.get("repo") or "?", rec.get("version") or str(rec.get("sha") or "")[:7])
    if rec["state"] == PENDING:
        files = rec.get("files")
        extra = ", %d file%s" % (files, "" if files == 1 else "s") if isinstance(files, int) else ""
        rules = " (changes the realm's own rules)" if rec.get("rules_changed") else ""
        if isinstance(rec.get("pack"), dict):
            extra += ", pack %.1f MB, %s files" % ((rec["pack"].get("size") or 0) / 1e6, rec["pack"].get("files"))
        return "%s: pending (%s%s)%s; expires %s" % (rec["id"], what, extra, rules, rec["expires"])
    return "%s: %s (%s): %s" % (rec["id"], rec["state"], what, rec.get("reason") or "")


def main(args):
    """zeus queue: process requests/ with repos.json; a broken repos.json refuses every request rather than leaving it."""
    cfg = config.check(args.file)
    if cfg.errors:
        for e in cfg.errors:
            print("error: " + e, file=sys.stderr)
        print("zeus queue: repos.json has %d error%s; every waiting request is refused until it is fixed."
              % (len(cfg.errors), "" if len(cfg.errors) == 1 else "s"), file=sys.stderr)
        cfg = None
    store = Store()
    recs = process(store, cfg, out=print)
    if not recs:
        print("zeus queue: nothing waiting")
    return 0 if cfg is not None else 1
