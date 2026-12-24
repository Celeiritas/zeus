"""zeus deploy-run <id> (docs/design.md §5; issue #8): the deploy itself, started detached by `zeus approve` under
systemd-run. One at a time (a lock file under the data folder). It runs only a record that was approved and whose
approval is a signed line in the log; it fetches main of the allowlisted url again, checks the commit is on it, checks
out exactly that commit (detached, hooks off, no submodules), runs that commit's scripts/deploy.sh --no-pull, waits for
the health check from the fixed list, and records the result. A failure before ZEUS_STAGE=install holds (nothing was
changed); one after it puts back what was live before, once (docs/design.md §6, issue #9)."""
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

from zeus import alert, approve, config, log, queue, staged, version

STAGE_LINE = "ZEUS_STAGE=install"
HISTORY = 10
HEALTH_POLL_S = 1.0
HTTP_S = 5.0                       # for one whole health answer, not for each read


# ---- the run log -----------------------------------------------------------------------------------------------------
class RunLog:
    """log/deploy-<id>.log: Zeus's own steps as "zeus: ..." lines, then the script's output as it comes."""
    def __init__(self, store, rid):
        self.path = store.data / "log" / ("deploy-%s.log" % rid)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a", encoding="utf-8")

    def zeus(self, text):
        self.f.write("zeus: %s %s\n" % (queue.stamp(queue.now_local()), text))
        self.f.flush()

    def raw(self, line):
        self.f.write(line if line.endswith("\n") else line + "\n")
        self.f.flush()

    def close(self):
        self.f.close()


# ---- state/<repo>.json -----------------------------------------------------------------------------------------------
def state_path(store, repo_key):
    return store.data / "state" / (repo_key.replace("/", "--") + ".json")


def read_state(store, repo_key):
    return store.deployed(repo_key) or {"repo": repo_key, "deployed": None, "previous": None, "history": []}


def write_state(store, repo_key, st):
    p = state_path(store, repo_key)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def record_deployed(store, rec, now):
    """The new deployed entry; the old one becomes previous and goes on top of history (10 kept)."""
    st = read_state(store, rec["repo"])
    entry = {"sha": rec["sha"], "version": rec["version"], "at": queue.stamp(now), "id": rec["id"],
             "approval": (rec.get("approval") or {}).get("by")}
    if isinstance(rec.get("pack"), dict):
        entry["pack"] = rec["pack"].get("sha256")
    old = st.get("deployed")
    if old and old.get("sha") != rec["sha"]:
        st["previous"] = old
        st["history"] = ([old] + [h for h in st.get("history") or [] if h.get("sha") != old.get("sha")])[:HISTORY]
    st["repo"], st["deployed"] = rec["repo"], entry
    write_state(store, rec["repo"], st)
    return st


def way_back(st, sha):
    """What a failed run of sha puts back: the commit that was live before it. When that is sha itself (installed once
    more), the one before it, state.previous. None when there is none. plugin/page.js has the same rule (wayBack)."""
    live = st["deployed"]
    return st["previous"] if live and live["sha"] == sha else live


# ---- state/<repo>.unfinished: what is installed is in doubt ---------------------------------------------------------
def unfinished_path(store, repo_key):
    return state_path(store, repo_key).with_suffix(".unfinished")


def in_doubt(store, repo_key):
    """Did a deploy start that did not end well (cut off, or failed and not put back)? Then state.deployed may not be what
    is on disk. Only the file's absence says no; what is in it does not matter."""
    try:
        os.lstat(unfinished_path(store, repo_key))
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def begin(store, rec):
    """Note, on disk before anything runs, that this run may change what is installed. False when an earlier run left its
    own note: that doubt stays until a deploy ends well, also when this one changes nothing."""
    p = unfinished_path(store, rec["repo"])
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rec["id"] + "\n")
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":                                     # the name too, so a power cut does not lose it
            folder = os.open(p.parent, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
    except FileExistsError:
        return False
    except OSError as e:
        raise Failed("could not note in %s that a deploy starts (%s); nothing was run." % (config.short(p), e.strerror))
    return True


def settle(store, repo_key):
    """What is installed is certain again: the deploy ended well, changed nothing, or was put back."""
    unfinished_path(store, repo_key).unlink(missing_ok=True)


# ---- the steps -------------------------------------------------------------------------------------------------------
class Failed(Exception):
    """A step failed; the message is the plain-sentence reason for the card. after_install: what runs may have changed
    (the script passed ZEUS_STAGE=install, timed out, or the health check never passed), so the previous goes back."""
    def __init__(self, message, after_install=False):
        super().__init__(message)
        self.after_install = after_install


def approved_in_log(store, rec):
    """The record's approval is a signed line in the approvals log with the same id, sha, action and sig."""
    sig = (rec.get("approval") or {}).get("sig")
    if not sig:
        return False
    for _, _, entry in log.entries(store):
        if entry and entry.get("sig") == sig and entry.get("id") == rec["id"] and entry.get("sha") == rec["sha"] \
                and entry.get("action") == rec.get("action", "deploy") and entry.get("action") in ("deploy", "rollback"):
            if rec.get("kind") == config.STAGED and entry["action"] == "deploy" and \
                    (entry.get("pack") or {}).get("sha256") != (rec.get("pack") or {}).get("sha256"):
                return False                     # the approval was for another pack
            return log.check(entry)
    return False


def check_health_config(repo):
    """The same rule check-config applies, again at run time: one of http (127.0.0.1), service, exec (fixed list)."""
    h = repo.health if isinstance(repo.health, dict) else {}
    shapes = [s for s in config.HEALTH_SHAPES if s in h]
    if len(shapes) != 1 or set(h) - set(config.HEALTH_SHAPES):
        raise Failed("the health check of %s is not one of http, service or exec; nothing was run." % repo.key)
    shape, value = shapes[0], h[shapes[0]]
    if shape == "http" and not (isinstance(value, str) and config.HEALTH_HTTP.match(value)):
        raise Failed("health.http %r is not a URL on 127.0.0.1; nothing was run." % (value,))
    if shape == "service" and not (isinstance(value, str) and config.UNIT.match(value)):
        raise Failed("health.service %r is not a unit name; nothing was run." % (value,))
    if shape == "exec" and value not in config.HEALTH_EXEC:
        raise Failed("health.exec %r is not one of %s; Zeus never runs a command named in config, so nothing was run."
                     % (value, ", ".join(config.HEALTH_EXEC)))
    return shape, value


def prepare_clone(store, repo, out):
    """The clone at path: made on the first deploy (no checkout, hooks off), else the one that is there."""
    path = repo.path
    if (path / ".git").exists():
        return path
    if path.exists() and any(path.iterdir()):
        raise Failed("%s exists, is not empty and is not a git clone; Zeus deploys only into his own clone."
                     % config.short(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    out("making the clone %s" % config.short(path))
    code, _, err = queue.git(["clone", "--quiet", "--no-checkout", repo.url, str(path)], env=queue.git_env(repo),
                             timeout=600)
    if code != 0:
        raise Failed("could not clone %s: %s" % (repo.url, err.strip() or "git exit %d" % code))
    return path


def checkout(store, repo, rec, out, on_main=True):
    """Fetch main again, check the commit is on it, refuse submodules, check out the commit detached. on_main=False for
    a commit that was approved and deployed before (a rollback, a restore): it only has to exist in the clone."""
    path = prepare_clone(store, repo, out)
    fetch = queue.Fetch(store, repo)
    if not fetch.run():
        raise Failed(fetch.error)
    if fetch.where != path:
        raise Failed("the fetch did not go into the clone %s" % config.short(path))
    if on_main and not fetch.on_main(rec["sha"]):
        raise Failed("commit %s is not on %s of %s; nothing was run." % (rec["sha"][:7], config.BRANCH, rec["repo"]))
    code, tree, err = queue.git(["ls-tree", "-r", rec["sha"]], cwd=path)
    if code != 0:
        raise Failed("cannot read the tree of %s: %s" % (rec["sha"][:7], err.strip()))
    if any(l.startswith("160000 ") for l in tree.splitlines()) or "\t.gitmodules" in tree:
        raise Failed("commit %s uses submodules, which Zeus refuses; nothing was run." % rec["sha"][:7])
    if not any(l.endswith("\t" + config.DEPLOY_SCRIPT) for l in tree.splitlines()):
        raise Failed("commit %s has no %s; nothing was run." % (rec["sha"][:7], config.DEPLOY_SCRIPT))
    code, _, err = queue.git(["checkout", "--quiet", "--detach", rec["sha"]], cwd=path)
    if code != 0:
        raise Failed("could not check out %s in %s (%s). Nobody should edit Zeus's clone; look at `git status` there."
                     % (rec["sha"][:7], config.short(path), err.strip()))
    code, ver, _ = queue.git(["show", "%s:VERSION" % rec["sha"]], cwd=path)
    out("checked out %s (detached) in %s" % (rec["sha"][:7], config.short(path)))
    return path, ver.strip() if code == 0 else None


def run_script(path, rec, timeout, runlog):
    """bash scripts/deploy.sh --no-pull in the clone. Returns (exit code or None on timeout, install stage reached)."""
    env = dict(os.environ, ZEUS_ID=rec["id"], ZEUS_SHA=rec["sha"], ZEUS_PREVIOUS=rec.get("previous") or "")
    return run_bash([config.DEPLOY_SCRIPT, "--no-pull"], path, env, timeout, runlog)


def run_bash(args, cwd, env, timeout, runlog):
    """bash <args> with the output into the run log. Returns (exit code or None on timeout, install stage reached)."""
    bash = shutil.which("bash") or "bash"          # which(): on a PC, PATH's Git Bash, not System32's WSL bash
    kw = {"start_new_session": True} if os.name != "nt" else {}
    p = subprocess.Popen([bash] + list(args), cwd=str(cwd), env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                         errors="replace", **kw)
    stage = {"install": False}

    def pump():
        for line in p.stdout:
            runlog.raw(line)
            if line.strip() == STAGE_LINE:
                stage["install"] = True
    t = threading.Thread(target=pump, daemon=True)
    t.start()
    try:
        code = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if os.name != "nt":
                os.killpg(p.pid, 9)
            else:
                p.kill()
        except OSError:
            pass
        p.wait()
        code = None
    t.join(timeout=5)
    try:
        p.stdout.close()
    except OSError:
        pass
    return code, stage["install"]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None                                             # so a redirect is the answer itself: an HTTPError 302


def http_answer(url):
    """GET a health address: (status, the JSON object it answers or None). Raises when there is no whole answer in
    HTTP_S seconds; no redirect is followed and no proxy is used, so no other address can answer for the program."""
    got = []

    def ask():
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
            with opener.open(url, timeout=HTTP_S) as r:
                got.append((r.status, r.read(65536)))
        except Exception as e:
            got.append(e)
    t = threading.Thread(target=ask, daemon=True)               # a read's own timeout starts again at every byte
    t.start()
    t.join(HTTP_S)
    if not got:
        raise TimeoutError("no whole answer in %g s" % HTTP_S)
    if isinstance(got[0], Exception):
        raise got[0]
    status, body = got[0]
    try:
        doc = json.loads(body)
    except ValueError:
        doc = None
    return status, doc if isinstance(doc, dict) else None


def installed(store, repo, sha):
    """Is this the commit Zeus deployed last, and does the program say it runs that version? Only a clear yes counts:
    no health.http address, no answer, another version (installed by hand), a broken state file or a deploy that did not
    end well since (in_doubt) is a no, so Zeus asks."""
    live = read_state(store, repo.key)["deployed"] or {}
    if live.get("sha") != sha or not live.get("version") or in_doubt(store, repo.key):
        return False
    return running(repo) == live["version"]


def running(repo):
    """The version the program says it runs, at its health.http address; None when it has none or gives no clear answer."""
    try:
        shape, value = check_health_config(repo)
        status, doc = http_answer(value) if shape == "http" else (None, None)
    except Exception:                                           # as in health_once: whatever it is, it is no answer
        return None
    version = doc.get("version") if status == 200 and doc is not None else None
    return version if isinstance(version, str) and version else None


def numbers(version):
    """'4.36.0' -> [4, 36, 0, 0]; None for anything that is not numbers and dots (plugin/plugin.py vtuple(), the same)."""
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,9}){0,3}", version):
        return None
    n = [int(x) for x in version.split(".")]
    return n + [0] * (4 - len(n))


def newer_live(store, repo, fetch, rec):
    """What runs now, in words, when the request is older than that; else None. The newest request replaces the ones that
    wait, but a version installed by hand, or a message that comes late, leaves one behind. When what runs is Zeus's own
    last deploy (or gives no answer) the commits decide: a newer commit may carry a lower version, and a main that was
    set back makes nothing older. When something else runs, only its version is known, so the numbers decide."""
    live, runs = read_state(store, repo.key)["deployed"] or {}, running(repo)
    if live.get("sha") and runs in (None, live.get("version")):
        behind = fetch.older(rec["sha"], live["sha"]) and fetch.on_main(live["sha"])
        return (live.get("version") or live["sha"][:7]) if behind else None
    a, b = numbers(rec.get("version")), numbers(runs)
    return runs if a and b and a < b else None


def health_once(shape, value, want_version):
    """One try of the health check. Returns None when healthy, else why not."""
    if shape == "http":
        try:
            status, doc = http_answer(value)
        except Exception as e:                                  # refused, timeout, HTTP error: not healthy yet
            return "GET %s: %s" % (value, e)
        if status != 200:
            return "GET %s answered %d" % (value, status)
        if doc and "version" in doc and want_version and str(doc["version"]) != want_version:
            return "GET %s says version %s, the commit is %s" % (value, doc["version"], want_version)
        return None
    if shape == "service":
        cmd = approve.command("ZEUS_SYSTEMCTL", "systemctl") + ["--user", "is-active", "--quiet", value]
    else:                                                       # exec, from the fixed list only
        agent = value.split()[0]
        cmd = approve.command("ZEUS_HEALTH_" + agent.upper(), agent) + ["check-config"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "%s: %s" % (" ".join(cmd[-3:]), e)
    return None if r.returncode == 0 else "%s exited %d" % (value if shape == "exec" else "is-active " + value,
                                                            r.returncode)


def wait_healthy(shape, value, want_version, wait_s, runlog):
    deadline = time.monotonic() + wait_s
    why = health_once(shape, value, want_version)
    while why and time.monotonic() < deadline:
        time.sleep(HEALTH_POLL_S)
        why = health_once(shape, value, want_version)
    runlog.zeus("health: %s" % ("ok" if why is None else "not passing: " + why))
    return why


# ---- the run ---------------------------------------------------------------------------------------------------------
def deploy_line(store, rec, outcome, reason, stage, now):
    try:
        log.append(store, {"t": queue.stamp(now), "id": rec["id"], "repo": rec["repo"], "sha": rec["sha"],
                           "version": rec["version"], "outcome": outcome, "reason": reason, "install_stage": stage,
                           "zeus": version()}, kind="deploys", when=now)
    except log.LogError:
        pass                     # the record and the run log still say what happened


def advance(store, rec):
    with store.lock():
        store.advance(rec)


def close_cut_off(store):
    """Whoever holds the deploy lock knows that no other deploy is alive, whatever a record says: a reboot or a kill ended
    it. Said on the record now, or it would look alive for as long as this run holds the lock."""
    for rec in store.pending(("deploying",)):
        rec.update(state="failed", reason=queue.CUT_OFF, deploy=dict(rec.get("deploy") or {}, outcome="failed"))
        advance(store, rec)


def run(store, cfg, rid, out=None):
    """The whole deploy (or hand rollback) of one approved record. Returns 0 deployed · 1 failed, rolled back or refused.
    A failure before ZEUS_STAGE=install changed nothing: the record is failed and Zeus holds. A failure after it, a
    timeout, or a health check that never passes puts back what was live before this run (way_back), once.
    Zeus never retries on his own. A request the owner declined before its turn came ends quietly, with 0."""
    out = out or (lambda s: None)
    if store.read(rid) is None:
        out("zeus deploy-run: no request %s." % rid)
        return 1
    with queue.Lock(store.run_lock(rid)):       # first its own: the sign that this run lives, also while it waits
        try:
            with queue.Lock(store.data / "lock"):
                return _run(store, cfg, rid, out)
        finally:
            with contextlib.suppress(OSError):  # Windows keeps an open file; a leftover means nothing
                store.run_lock(rid).unlink()


def _not_approved(rid, state, out):
    if state == "declined":
        out("zeus deploy-run: %s is declined; nothing was run." % rid)
        return 0
    out("zeus deploy-run: %s is %s, not approved; nothing was run." % (rid, state))
    return 1


def _run(store, cfg, rid, out):
    """run(), once it is this run's turn."""
    close_cut_off(store)
    rec = store.read(rid)
    if rec["state"] != "approved":
        return _not_approved(rid, rec["state"], out)
    if not approved_in_log(store, rec):
        out("zeus deploy-run: %s has no signed approval in the log; nothing was run." % rid)
        return 1
    runlog = RunLog(store, rid)
    say = lambda t: (runlog.zeus(t), out(t))
    repo = cfg.repos.get(rec["repo"]) if cfg else None
    rollback = rec.get("action") == "rollback"
    stage, noted, started = False, False, queue.now_local()
    st = read_state(store, rec["repo"])
    live, back_to = st["deployed"], way_back(st, rec["sha"])   # what runs now; what a failure puts back
    rec["state"] = "deploying"
    rec["deploy"] = dict({"unit": "zeus-deploy-" + rid}, **(rec.get("deploy") or {}))
    rec["deploy"].update(started=True, run_started=queue.stamp(started), log=config.short(runlog.path))
    try:
        advance(store, rec)
    except queue.Moved as e:                               # declined since the look above
        runlog.close()
        return _not_approved(rid, e.state, out)
    try:
        if repo is None:
            raise Failed("%s is not in repos.json; nothing was run." % rec["repo"])
        if not rollback and (rec.get("kind") == config.STAGED) != repo.staged:
            raise Failed("%s changed kind in repos.json since this request; nothing was run." % rec["repo"])
        shape, value = check_health_config(repo)
        if rollback:
            prev = st["previous"] or {}
            if prev.get("sha") != rec["sha"]:
                raise Failed("the previous commit of %s is no longer %s (something was deployed since the rollback "
                             "was approved); nothing was run." % (rec["repo"], rec["sha"][:7]))
            say("rolling %s back to %s (%s)" % (rec["repo"], rec["version"] or "", rec["sha"][:7]))
        else:
            say("deploying %s %s (%s)" % (rec["repo"], rec["version"] or "", rec["sha"][:7]))
        noted = begin(store, rec)
        if repo.staged:
            stage = attempt_staged(store, repo, rec, live, rollback, shape, value, cfg, runlog, say)
        else:
            path, ver = checkout(store, repo, rec, say, on_main=not rollback)
            stage = attempt(path, rec, ver, shape, value, cfg, runlog, say)
    except Failed as e:
        now = queue.now_local()
        stage = stage or e.after_install
        rec["deploy"].update(finished=queue.stamp(now), install_stage=stage)
        name = rec["repo"].split("/")[-1]
        this = rec["version"] or rec["sha"][:7]
        if not stage:
            if noted:
                settle(store, rec["repo"])
            rec["state"], rec["reason"] = "failed", str(e)
            rec["deploy"]["outcome"] = "failed"
            advance(store, rec)
            say("failed before the install began, so nothing was changed; holding: %s" % e)
            deploy_line(store, rec, "failed", str(e), stage, now)
            alert.raise_("zeus-deploy", "warn", "%s %s failed before the install; nothing was changed: %s"
                         % (name, this, e), now)
            runlog.close()
            return 1
        say("failed after the install had begun: %s" % e)
        back = restore(store, repo, rec, live, back_to, cfg, runlog, say)
        now = queue.now_local()
        old = back_to and (back_to.get("version") or back_to["sha"][:7])
        if back is True:
            if back_to is not live:          # an install of the live commit once more: the one before it runs now
                record_rolled_back(store, rec, back_to, now, back_to.get("approval"))
            settle(store, rec["repo"])
            rec["state"] = "rolled-back"
            rec["reason"] = "%s; %s was put back and is healthy." % (str(e).rstrip("."), old)
            rec["deploy"]["outcome"] = "rolled-back"
            rec["deploy"]["restored"] = {"sha": back_to["sha"], "version": back_to.get("version")}
            advance(store, rec)
            deploy_line(store, rec, "rolled-back", rec["reason"], stage, now)
            alert.raise_("zeus-deploy", "warn", "%s %s failed and %s was put back: %s" % (name, this, old, e), now)
            say("rolled back: %s %s runs again" % (rec["repo"], old))
            runlog.close()
            return 1
        if back is None:
            message = "%s %s failed and there is no earlier approved commit to put back" % (name, this)
        else:
            message = "%s %s failed and %s could not be restored" % (name, this, old)
        rec["state"], rec["reason"] = "failed", "%s; %s." % (str(e).rstrip("."), message[len(name) + 1:])
        rec["deploy"]["outcome"] = "failed"
        advance(store, rec)
        deploy_line(store, rec, "failed", rec["reason"], stage, now)
        alert.raise_("zeus-deploy", "alert", message, now)
        say("failed: %s. Nothing more is tried; look at this log and the Throne." % message)
        runlog.close()
        return 1
    now = queue.now_local()
    if rollback:
        record_rolled_back(store, rec, rec, now, (rec.get("approval") or {}).get("by"))
    else:
        record_deployed(store, rec, now)
    settle(store, rec["repo"])
    rec["state"] = "deployed"
    rec.pop("reason", None)
    rec["deploy"].update(finished=queue.stamp(now), outcome="deployed", install_stage=stage)
    advance(store, rec)
    deploy_line(store, rec, "deployed", None, stage, now)
    alert.clear()
    say("%s %s %s (%s)" % ("rolled back to" if rollback else "deployed", rec["repo"], rec["version"] or "",
                           rec["sha"][:7]))
    runlog.close()
    return 0


def attempt(path, rec, ver, shape, value, cfg, runlog, say):
    """Run the script on what is checked out and wait for health. Returns the install stage; raises Failed."""
    say("running %s --no-pull" % config.DEPLOY_SCRIPT)
    code, stage = run_script(path, rec, cfg.deploy_timeout_s, runlog)
    return judge(config.DEPLOY_SCRIPT, code, stage, ver, shape, value, cfg, runlog)


def judge(what, code, stage, ver, shape, value, cfg, runlog):
    """The script's exit and the health check: returns the install stage, or raises Failed (hold vs roll back)."""
    if code is None:
        raise Failed("%s did not finish in %g s and was stopped" % (what, cfg.deploy_timeout_s)
                     + (", after the install had begun." if stage else "."), after_install=True)
    if code != 0:
        raise Failed("%s exited %d %s." % (what, code, "after the install had begun" if stage
                     else "before the install began, so nothing was changed"), after_install=stage)
    why = wait_healthy(shape, value, ver, cfg.health_wait_s, runlog)
    if why:
        raise Failed("the health check did not pass in %g s: %s." % (cfg.health_wait_s, why), after_install=True)
    return stage


def restore(store, repo, rec, live, back_to, cfg, runlog, say):
    """Put back_to back (way_back): its commit, its own deploy script, its health. True when it came back, None when there
    was nothing to put back, False when that failed too. Tried once; never again on its own."""
    if not back_to:
        say("there is no earlier approved commit of %s to put back." % rec["repo"])
        return None
    old = back_to.get("version") or back_to["sha"][:7]
    say("putting back %s (%s), %s, because the install of %s had begun"
        % (old, back_to["sha"][:7], "the commit that was live before this run" if back_to is live else "the version before it",
           rec["version"] or rec["sha"][:7]))
    back = {"id": rec["id"], "sha": back_to["sha"], "previous": rec["sha"], "repo": rec["repo"],
            "version": back_to.get("version") or ""}
    try:
        shape, value = check_health_config(repo)
        if repo.staged:             # the previous set-aside copy, through the same fixed install script
            attempt_staged(store, repo, back, {"sha": rec["sha"], "version": rec.get("version")}, True, shape, value,
                           cfg, runlog, say)
        else:
            path, ver = checkout(store, repo, back, say, on_main=False)
            attempt(path, back, ver, shape, value, cfg, runlog, say)
    except Failed as e:
        say("putting back %s failed too: %s" % (old, e))
        return False
    return True


def attempt_staged(store, repo, rec, current, rollback, shape, value, cfg, runlog, say):
    """A staged pack (docs/design.md §15.4): the fixed install script, checked again; for an install, main fetched
    again and the pack copied into Zeus's own folder while hashing, then checked on that copy; then
    `bash <install> install <copy> <version> <sha>` or `bash <install> rollback <version> <sha>` and the health
    check. current is what runs now (ZEUS_PREVIOUS). Returns the install stage; raises Failed."""
    problems = config.install_problems(repo.install, repo.staging)
    if problems:
        raise Failed("the install script %s %s Nothing was run." % (config.short(repo.install) if repo.install else "",
                                                                    problems[0]))
    packs = store.data / "packs"
    packs.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, ZEUS_ID=rec["id"], ZEUS_SHA=rec["sha"], ZEUS_VERSION=rec.get("version") or "",
               ZEUS_PREVIOUS=(current or {}).get("sha") or "", ZEUS_PREVIOUS_VERSION=(current or {}).get("version") or "")
    if rollback:
        args = ["rollback", rec.get("version") or "", rec["sha"]]
    else:
        fetch = queue.Fetch(store, repo)
        if not fetch.run():
            raise Failed(fetch.error)
        if not fetch.on_main(rec["sha"]):
            raise Failed("commit %s is not on %s of %s; nothing was run." % (rec["sha"][:7], config.BRANCH, rec["repo"]))
        copy = packs / (rec["id"] + ".tgz")
        try:
            got = staged.verify(rec, repo, copy_to=copy)
        except staged.Refused as e:
            raise Failed("%s; nothing was run." % e)
        say("pack checked: %s, sha256 %s, %s files, VERSION %s; installing from Zeus's copy %s"
            % (rec["pack"]["name"], got[:12], rec["pack"]["files"], rec["version"], config.short(copy)))
        env.update(ZEUS_PACK_FILES=str(rec["pack"]["files"]), ZEUS_PACK_SHA256=got)
        args = ["install", copy.as_posix(), rec["version"], rec["sha"]]
    say("running the install script %s %s %s" % (config.short(repo.install), args[0], args[-2]))
    code, stage = run_bash([str(repo.install)] + args, packs, env, cfg.deploy_timeout_s, runlog)
    return judge("the install script", code, stage, rec.get("version") or None, shape, value, cfg, runlog)


def record_rolled_back(store, rec, to, now, approval):
    """previous (the commit `to`) was put back, by hand or because an install of the live commit once more failed: it
    becomes deployed and the stack moves one step (what it replaced is gone)."""
    st = read_state(store, rec["repo"])
    hist = [h for h in st.get("history") or [] if h.get("sha") != to["sha"]]
    entry = dict(st.get("previous") or {}, at=queue.stamp(now), id=rec["id"], approval=approval)
    st["deployed"] = entry
    st["previous"] = hist[0] if hist else None
    st["history"] = hist[:HISTORY]
    write_state(store, rec["repo"], st)
    return st


def main(args):
    cfg = config.check(getattr(args, "file", None))
    if cfg.errors:
        print("zeus deploy-run: %s has errors; run `zeus check-config`." % config.short(cfg.path), file=sys.stderr)
        cfg = None
    return run(queue.Store(), cfg, args.id, out=print)
