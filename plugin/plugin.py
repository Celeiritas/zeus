"""Zeus · Throne, the Elaia server plugin `throne` (docs/design.md §9, docs/contract.md).

Reads are file reads under Zeus's data folder (queue/, queue/.done/, state/, log/) and change nothing: a waiting
request past its expiry is shown as expired, and Zeus marks it so himself when he next reads the queue. Since 0.7.0 a
read also asks each repository's `health.http` address on 127.0.0.1 which version really runs (`running_version()`:
GET only, 1 s, kept 30 s), so the page never calls an older record "live"; a write never asks. The decision
inbox (queue/ask-*.json, docs/design.md §14) is read the same way: open asks come first under "Needs your yes", and a tap on an
option runs `zeus answer <id> --index <n>`. Every write
runs the zeus command with fixed arguments and returns what Zeus said; Zeus (and Janus behind him) decides. The plugin
never decides, never writes a file and never runs a shell.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ID = re.compile(r"^\d{8}-\d{6}-[A-Za-z0-9._-]{1,100}$")
ASK_ID = re.compile(r"^ask-\d{8}-\d{6}-[a-z0-9][a-z0-9-]{0,39}(-\d{1,3})?$")   # zeus/asks.py ID
SHA = re.compile(r"^[0-9a-f]{40}$")
WORD = re.compile(r"^[a-z][a-z-]{0,23}$")
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")   # owner/name: never "..", never a flag
WAITING = ("pending", "held")
RUNNING = ("approved", "deploying")
STAGES = ("fetch", "checkout", "build", "install", "health")
# what each stage leaves in log/deploy-<id>.log (zeus/deploy.py): the stage has begun once one of its marks is there.
# A staged pack (docs/design.md §15) has no checkout or build of its own: its pack check and install script stand in.
MARKS = (("fetch", ("zeus: ",)), ("checkout", ("checked out ", "pack checked: ")),
         ("build", ("running scripts/deploy.sh", "running the install script")),
         ("install", ("ZEUS_STAGE=install",)), ("health", ("health: ",)))
HISTORY = 60          # rows the page gets; everything stays in queue/.done/
ASKED = 10            # answered and expired asks the page gets; every record stays in queue/
TAIL = 80             # log lines the page gets
# What really runs (0.7.0): a repository whose health is { "http": ... } is asked for its JSON `version`. Only this machine
# (the literal address 127.0.0.1, so no name lookup and no proxy), GET only, no redirect followed, 1 s in all, 64 KB at most,
# the answer kept 30 s. Any failure is "unknown", never an error on the page. post() never asks.
# ASCII digits only, and always fullmatch(): no Unicode digits, no trailing newline (review F4)
HEALTH_URL = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})(/[!-~]*)?", re.ASCII)
VERSION_TEXT = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,39}", re.ASCII)
VERSION_NUM = re.compile(r"[0-9]{1,9}(\.[0-9]{1,9}){0,3}", re.ASCII)
ASK_S, KEEP_S, MAX_READ = 1.0, 30.0, 64 * 1024
_kept, _kept_lock = {}, threading.Lock()
_tick = time.monotonic   # the clock of the 30 s keep (tests replace it)


def data():
    return Path(os.path.expanduser(os.environ.get("ZEUS_DATA") or "~/.local/share/zeus"))


def zeus_bin():
    """The zeus command: $ZEUS_BIN (tests), else on PATH, else ~/.local/bin/zeus (Elaia's unit may have a short PATH)."""
    return os.environ.get("ZEUS_BIN") or shutil.which("zeus") or os.path.expanduser("~/.local/bin/zeus")


def _read(p):
    try:
        doc = json.loads(Path(p).read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _records(folder, limit=None):
    """The records in a folder, newest first (an id starts with its time). Broken files are skipped, never fixed."""
    try:
        paths = sorted(Path(folder).glob("*.json"), reverse=True)
    except OSError:
        return []
    out = []
    for p in paths:
        if p.name.startswith("ask-"):       # the decision inbox's records share queue/; asks() reads them
            continue
        rec = _read(p)
        if rec and isinstance(rec.get("id"), str):
            out.append(rec)
            if limit and len(out) >= limit:
                break
    return out


def _when(s):
    try:
        t = datetime.fromisoformat(str(s))
        return t if t.tzinfo else t.astimezone()
    except ValueError:
        return None


def _config():
    return _read(os.path.expanduser(os.environ.get("ZEUS_CONFIG") or "~/.config/zeus/repos.json")) or {}


def kinds():
    """repos.json's kind per repository ("git" or "staged-pack"), for the page's wording only; Zeus decides."""
    repos = _config().get("repos")
    return {k: ("staged-pack" if isinstance(v, dict) and v.get("kind") == "staged-pack" else "git")
            for k, v in (repos.items() if isinstance(repos, dict) else []) if isinstance(k, str)}


def repo_keys():
    """The repositories Zeus deploys: repos.json's keys, plus any that have a state file (repos.json may be unreadable)."""
    keys = []
    cfg = _config()
    if isinstance(cfg.get("repos"), dict):
        keys = [k for k in cfg["repos"] if isinstance(k, str) and REPO.match(k)]
    for p in sorted((data() / "state").glob("*--*.json")) if (data() / "state").is_dir() else []:
        k = p.stem.replace("--", "/", 1)
        if REPO.match(k) and k not in keys:
            keys.append(k)
    return keys


def log_path(rid):
    return data() / "log" / ("deploy-%s.log" % rid)


def log_tail(rid, n=TAIL):
    try:
        with open(log_path(rid), encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []


def stages(rec, lines):
    """The five stages as the log shows them: done, now, todo or failed. The record's state says how it ended."""
    text = "\n".join(lines)
    reached = max([i for i, (_, marks) in enumerate(MARKS) if any(m in text for m in marks)], default=-1)
    state = rec.get("state")
    out = []
    for i, name in enumerate(STAGES):
        if state == "deployed":
            s = "done"
        elif state in ("failed", "rolled-back") and i == max(reached, 0):
            s = "failed"
        elif i < reached or (i == reached and state not in RUNNING):
            s = "done"
        elif i == reached or (reached < 0 and i == 0 and state in RUNNING):
            s = "now"
        else:
            s = "todo"
        out.append({"name": name, "state": s})
    return out


def _ask_version(url):
    """GET one health address on this machine and return its JSON `version`, or None for anything else.

    A plain socket to the literal address 127.0.0.1 (re-checked here; the file is not trusted): no name lookup, no proxy
    from the environment, no redirect (only a 200 counts), one fixed request line, 1 s for everything, 64 KB at most.
    Elaia's server is threaded, so asking her own health address from inside her request handler cannot block her."""
    m = HEALTH_URL.fullmatch(url) if isinstance(url, str) else None
    if not m or not 1 <= int(m.group(1)) <= 65535:
        return None
    port, path = int(m.group(1)), m.group(2) or "/"
    end, raw = time.monotonic() + ASK_S, b""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=ASK_S) as s:
            s.sendall(("GET %s HTTP/1.0\r\nHost: 127.0.0.1:%d\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
                       % (path, port)).encode("ascii"))
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                s.settimeout(left)
                chunk = s.recv(16384)
                if not chunk:
                    break
                raw += chunk
                if len(raw) > MAX_READ:
                    return None
    except (OSError, ValueError, UnicodeError):
        return None
    head, sep, body = raw.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split()
    if not sep or len(status) < 2 or not status[0].startswith(b"HTTP/") or status[1] != b"200":
        return None
    if any(h.lower().startswith(b"transfer-encoding:") for h in head.split(b"\r\n")[1:]):
        return None
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    v = doc.get("version") if isinstance(doc, dict) else None
    return v if isinstance(v, str) and VERSION_TEXT.fullmatch(v) else None


def running_version(url):
    """The version a health address answers, kept 30 s per address (a failure too, so a dead program costs 1 s per 30 s)."""
    with _kept_lock:
        hit = _kept.get(url)
        if hit and _tick() - hit[0] < KEEP_S:
            return hit[1]
    v = _ask_version(url)
    with _kept_lock:
        _kept[url] = (_tick(), v)
    return v


def vtuple(v):
    """'4.36.0' -> (4, 36, 0, 0); anything that is not numbers and dots -> None."""
    if not isinstance(v, str) or not VERSION_NUM.fullmatch(v):
        return None
    n = [int(x) for x in v.split(".")]
    return tuple(n + [0] * (4 - len(n)))


def drift(running, deployed):
    """How what runs compares with Zeus's own last deploy: same, newer, older, no-record (something runs, Zeus has no
    record) or unknown (nothing answered, or a version that is not numbers)."""
    if not running:
        return "unknown"
    if not deployed:
        return "no-record"
    a, b = vtuple(running.get("version")), vtuple(deployed.get("version"))
    if a is None or b is None:
        return "unknown"
    return "same" if a == b else "newer" if a > b else "older"


def deployed_now():
    """Per repository: Zeus's own record (state/<owner>--<name>.json `deployed`), what a rollback would put back
    (`previous`), and (0.7.0) what really answers now (`running`) with how the two compare (`drift`)."""
    out, kind = [], kinds()
    repos = _config().get("repos")
    repos = repos if isinstance(repos, dict) else {}
    for key in repo_keys():
        st = _read(data() / "state" / (key.replace("/", "--") + ".json")) or {}
        live = st.get("deployed") if isinstance(st.get("deployed"), dict) else None
        prev = st.get("previous") if isinstance(st.get("previous"), dict) else None
        health = repos.get(key, {}).get("health") if isinstance(repos.get(key), dict) else None
        url = health.get("http") if isinstance(health, dict) else None
        v = running_version(url) if isinstance(url, str) and HEALTH_URL.fullmatch(url) else None
        run = {"version": v} if v else None
        out.append({"repo": key, "kind": kind.get(key, "git"), "deployed": live, "previous": prev,
                    "running": run, "drift": drift(run, live)})
    return out


def is_stale(rec, live):
    """A waiting request whose version is older than what runs now: it needs nobody, it expires by itself. An equal
    version is not stale: it says nothing about which commit runs (a fix after review often keeps the version)."""
    run = next((d["running"] for d in live if d["repo"] == rec.get("repo") and d.get("running")), None)
    a, b = vtuple(rec.get("version")), vtuple(run.get("version")) if run else None
    return a is not None and b is not None and a < b


def alert():
    a = _read(os.path.expanduser(os.environ.get("ZEUS_ALERT") or "~/.local/state/argus-ui/alerts/zeus.json"))
    return {"level": a.get("level"), "message": str(a.get("message") or "")[:300], "since": a.get("since")} if a else None


def _ask(rec):
    """Only the fields the page shows, as text: an ask record is data from a session, never markup or a command."""
    a = rec.get("answer") if isinstance(rec.get("answer"), dict) else None
    opts = rec.get("options") if isinstance(rec.get("options"), list) else []
    return {"id": rec["id"], "state": str(rec.get("state") or ""), "project": str(rec.get("project") or ""),
            "title": str(rec.get("title") or ""), "context": str(rec.get("context") or ""),
            "options": [str(o) for o in opts][:8], "asked": rec.get("asked"), "expires": rec.get("expires"),
            "answer": {"option": str(a.get("option") or ""), "at": a.get("at"),
                       "by": a.get("by") if isinstance(a.get("by"), dict) else {}} if a else None}


def asks(now=None):
    """(open, finished): open asks oldest-asked first (the one waiting longest on top), and the last answered or expired
    ones newest first. An open ask past its expiry is shown as expired; Zeus records that himself."""
    now = now or datetime.now(timezone.utc).astimezone()
    try:
        paths = sorted((data() / "queue").glob("ask-*.json"), reverse=True)
    except OSError:
        return [], []
    opened, done = [], []
    for p in paths:
        rec = _read(p)
        if not rec or rec.get("id") != p.stem or not ASK_ID.match(p.stem):
            continue
        r = _ask(rec)
        exp = _when(r["expires"])
        if r["state"] == "open" and exp and exp <= now:
            r["state"] = "expired"
        (opened if r["state"] == "open" else done).append(r)
    return opened[::-1], done[:ASKED]


def snapshot(now=None):
    """Everything the page shows, from files only. Nothing is written."""
    now = now or datetime.now(timezone.utc).astimezone()
    q = data() / "queue"
    waiting, expired = [], []
    for rec in _records(q):
        if rec.get("state") not in WAITING:
            continue
        exp = _when(rec.get("expires"))
        if exp and exp <= now:          # shown as expired now; Zeus records it when he next lists the queue
            expired.append(dict(rec, state="expired", reason=rec.get("reason") or "expired before anyone approved it"))
        else:
            waiting.append(rec)
    done = _records(q / ".done", limit=HISTORY + 20)
    deploying = []
    for rec in done:
        if rec.get("state") in RUNNING:
            lines = log_tail(rec["id"], 15)
            deploying.append(dict(rec, stages=stages(rec, lines), tail=lines))
    history = expired + [dict(r, has_log=log_path(r["id"]).is_file()) for r in done if r.get("state") not in RUNNING]
    live = deployed_now()
    waiting = [dict(r, stale=is_stale(r, live)) for r in waiting]
    opened, asked = asks(now)
    return {"at": now.isoformat(timespec="seconds"), "line": status_line(waiting, live, opened, now),
            "asks": opened, "asked": asked,
            "waiting": waiting, "deploying": deploying, "deployed": live, "history": history[:HISTORY], "alert": alert()}


def _day(iso, now):
    t = _when(iso)
    if not t:
        return "soon"
    t = t.astimezone(now.tzinfo) if now.tzinfo else t
    return "today" if t.date() == now.date() else ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[t.weekday()]


def status_line(waiting, live, opened=(), now=None):
    """One sentence: questions, deploys that need a yes, old requests (older than what runs; they expire by
    themselves; "Nothing needs your yes" without a question or a deploy), and per repository the version that runs ("running") or, when nothing answers, Zeus's last deploy."""
    now = now or datetime.now(timezone.utc).astimezone()
    old = [r for r in waiting if r.get("stale")]
    n, q = len(waiting) - len(old), len(opened)
    parts = ["%d question%s for you" % (q, "" if q == 1 else "s")] if q else []
    if n or not q:
        parts.append("%d deploy%s waiting" % (n, "" if n == 1 else "s") if n else "Nothing needs your yes")
    if len(old) == 1:
        parts.append("1 old request, expires %s" % _day(old[0].get("expires"), now))
    elif old:
        parts.append("%d old requests, expire by %s" % (len(old), _day(max((str(r.get("expires") or "") for r in old)), now)))
    for d in live:
        k = d["repo"].split("/")[-1]
        if d.get("running"):
            parts.append("%s %s running" % (k, d["running"]["version"]))
        elif d["deployed"]:
            parts.append("%s %s deployed" % (k, d["deployed"].get("version") or str(d["deployed"].get("sha") or "")[:7]))
    return " · ".join(parts)


def home_status():
    """Elaia's Home (status v2): the line, and "needs you" with a verb-first button while something waits. Open asks
    count too: a question waiting for an answer needs the owner as much as a deploy waiting for a yes. An old request
    (stale: older than what runs) needs nobody and is not counted."""
    s = snapshot()
    w = [r for r in s["waiting"] if r.get("state") == "pending" and not r.get("stale")]
    q = len(s["asks"])
    if q and w:
        action = "Answer %d, review %d" % (q, len(w))
    elif q:
        action = "Answer %d question%s" % (q, "" if q == 1 else "s")
    elif len(w) == 1:
        action = "Review %s %s" % (str(w[0].get("repo") or "").split("/")[-1], w[0].get("version") or "")
    else:
        action = "Review %d deploys" % len(w)
    n = len(w) + q
    return {"line": s["line"], "needs": bool(n), "action": action.strip()[:32] if n else "", "count": n}


def summary():
    """GET api/throne/summary: the counts Elaia's Home (or any page) can show without reading the whole Throne."""
    s = snapshot()
    deploys = len([r for r in s["waiting"] if r.get("state") == "pending" and not r.get("stale")])
    return {"asks": len(s["asks"]), "deploys": deploys, "needs_you": len(s["asks"]) + deploys, "line": s["line"],
            "stale": len([r for r in s["waiting"] if r.get("stale")])}


# ---- Elaia's entry points --------------------------------------------------------------------------------------------
def get(path, query, ctx):
    if path == "":
        return 200, snapshot()
    if path == "status":
        return 200, home_status()
    if path == "summary":
        return 200, summary()
    if path == "log":
        rid = (query.get("id") or [""])[0]
        if not ID.match(rid):
            return 400, {"ok": False, "msg": "bad id"}
        rec = _read(data() / "queue" / ".done" / (rid + ".json")) or _read(data() / "queue" / (rid + ".json")) or {"state": ""}
        lines = log_tail(rid)
        return 200, {"id": rid, "state": rec.get("state"), "lines": lines, "stages": stages(rec, lines)}
    return 404, {"ok": False, "msg": "not found"}


def _who(ctx):
    """Who is asking, as tailscale serve says it: passed to Zeus, who has Janus check it. Never judged here."""
    h = getattr(ctx, "headers", None) or {}
    user = (h.get("Tailscale-User-Login") or "").strip()
    ip = (h.get("X-Forwarded-For") or "").split(",")[0].strip()
    return (["--user", user] if user else []) + (["--ip", ip] if ip else [])


def run(args):
    """Run zeus with fixed arguments (a list, never a shell). Returns (exit code, what Zeus said)."""
    env = {k: v for k, v in os.environ.items() if k not in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")}   # this is the Throne, never ssh
    try:
        p = subprocess.run([zeus_bin()] + args, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, env=env)
    except FileNotFoundError:
        return 127, "The zeus command is not installed on this machine (bash scripts/install.sh in the zeus repository)."
    except subprocess.TimeoutExpired:
        return 124, "Zeus did not answer within two minutes. Look at the Throne again in a moment; nothing is retried."
    said = "\n".join(x.strip() for x in (p.stdout, p.stderr) if x and x.strip())
    return p.returncode, said[-800:]


def post(path, body, ctx):
    rid, sha, repo = str(body.get("id", "")), str(body.get("sha", "")), str(body.get("repo", ""))
    if path == "approve":
        if not (ID.match(rid) and SHA.match(sha)):
            return 400, {"ok": False, "msg": "bad id or commit"}
        args = ["approve", rid, "--sha", sha] + _who(ctx)
    elif path == "decline":
        reason = str(body.get("reason", ""))
        if not (ID.match(rid) and WORD.match(reason)):
            return 400, {"ok": False, "msg": "bad id or reason word"}
        args = ["decline", rid, "--reason", reason] + _who(ctx)
    elif path == "rollback":
        if not (REPO.match(repo) and SHA.match(sha)):
            return 400, {"ok": False, "msg": "bad repository or commit"}
        args = ["rollback", repo, "--sha", sha] + _who(ctx)
    elif path == "recheck":
        if not REPO.match(repo):
            return 400, {"ok": False, "msg": "bad repository"}
        args = ["request", repo] + (["--again"] if body.get("again") is True else [])
    elif path == "seen":
        args = ["seen"]
    elif path == "answer":
        aid, index = str(body.get("id", "")), body.get("index")
        if not (ASK_ID.match(aid) and type(index) is int and 1 <= index <= 8):
            return 400, {"ok": False, "msg": "bad ask id or option"}
        who = _who(ctx)
        if "--user" not in who:     # the recorded login is the only record of who decided: no Janus is behind an answer
            return 403, {"ok": False, "msg": "no tailnet login on this request; open the Throne through tailscale serve"}
        args = ["answer", aid, "--index", str(index)] + who
    else:
        return 404, {"ok": False, "msg": "not found"}
    code, said = run(args)
    return 200, {"ok": code == 0, "code": code, "msg": said}
