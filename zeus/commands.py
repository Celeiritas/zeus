"""zeus request, decline and status (docs/design.md §3, §4; issue #4). request makes a record for the current main of
an allowlisted repository without waiting for Hermes; decline closes a waiting one with a signed line and no Janus
call (declining changes nothing); status is what the Throne page and `zeus status --json` read."""
import getpass
import json
import os
import re
import sys

from zeus import config, log, queue, version

REASON = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
CHANGELOG_LINES = 10
HISTORY = 10          # rows `zeus status` shows; everything stays in queue/.done/


def _blob(fetch, sha, name):
    code, out, err = queue.git(["show", "%s:%s" % (sha, name)], cwd=fetch.where)
    return out if code == 0 else None


def changelog_lines(text):
    """The bullet lines of the first section of a CHANGELOG.md, at most CHANGELOG_LINES."""
    lines, inside = [], False
    for line in (text or "").splitlines():
        if line.startswith("## "):
            if inside:
                break
            inside = True
        elif inside and line.startswith("- "):
            lines.append(line.rstrip())
            if len(lines) >= CHANGELOG_LINES:
                break
    return lines


def request(store, cfg, repo_key, now=None, out=None, again=False):
    """A record for the current main of an allowlisted repository, through the same admission as a Hermes message;
    with again, for the commit Zeus deployed last, so it can be installed once more. Returns the record, or None when
    there is none (unknown repository, broken config, a failed fetch, nothing to install again, or not now: another
    request waits or a deploy runs)."""
    now = now or queue.now_local()
    out = out or (lambda s: None)
    if cfg is None or repo_key not in cfg.repos:
        out("zeus request: %s is not in repos.json; nothing was fetched." % repo_key)
        return None
    repo = cfg.repos[repo_key]
    if repo.staged:
        out("zeus request: " + queue.STAGED_ONLY % repo_key + ".")
        return None
    store.make_folders()
    fetch = queue.Fetch(store, repo)
    if not fetch.run():
        out("zeus request: " + fetch.error)
        return None
    previous = ((store.deployed(repo_key) or {}).get("deployed") or {}).get("sha")
    if again:
        sha = previous
        if not sha:
            out("zeus request: Zeus has not deployed %s yet; there is nothing to install again." % repo_key)
            return None
    else:
        code, sha, err = queue.git(["rev-parse", "refs/remotes/origin/" + config.BRANCH], cwd=fetch.where)
        sha = sha.strip()
        if code != 0 or not queue.SHA.match(sha):
            out("zeus request: cannot read %s of %s after the fetch: %s" % (config.BRANCH, repo_key, err.strip()))
            return None
    code, subject, err = queue.git(["log", "-1", "--format=%s", sha], cwd=fetch.where)
    ver = _blob(fetch, sha, "VERSION")
    msg = {"type": queue.MESSAGE_TYPE, "repo": repo_key, "sha": sha,
           "previous": previous,
           "subject": subject.strip() if code == 0 else "", "version": (ver or "").strip(), "checks": "none",
           "changelog": changelog_lines(_blob(fetch, sha, "CHANGELOG.md")), "seen": queue.stamp(now)}
    try:
        rec = queue.admit(store, cfg, msg, now, again=again)
    except queue.NotNow as e:
        out("zeus request: %s" % e)
        return None
    out("Nothing new: %s %s is already installed." % (repo_key.split("/")[-1], rec["version"] or sha[:7])
        if rec.get("repeat") == "installed" else queue.line(rec))
    return rec


def decline(store, rid, reason, user=None, ip=None, now=None, out=None):
    """A waiting request (pending or held), or one whose deploy has not begun (approved) → declined, with a signed line in the approvals log and no Janus call. Returns
    the exit status."""
    now = now or queue.now_local()
    out = out or (lambda s: None)
    if not REASON.match(reason or ""):
        out("zeus decline: the reason is one word of lowercase letters, digits and dashes (e.g. not-now), not %r." % reason)
        return 2
    by = {"user": user or getpass.getuser(), "via": "elaia" if user else "ssh"}
    if ip:
        by["ip"] = ip
    with store.lock():
        queue.expire(store, now)
        rec = store.read(rid)
        if rec is None:
            out("zeus decline: no request %s." % rid)
            return 1
        if "declined" not in queue.NEXT.get(rec["state"], ()):
            out("zeus decline: %s is %s, not pending; only a waiting request can be declined." % (rid, rec["state"]))
            return 1
        try:
            entry = log.sign({"t": queue.stamp(now), "id": rid, "action": "decline", "repo": rec["repo"],
                              "sha": rec["sha"], "version": rec["version"], "by": by, "reason": reason,
                              "janus": "not asked", "zeus": version()})
        except log.LogError as e:
            out("zeus decline: " + str(e))
            return 1
        rec["state"] = "declined"
        rec["reason"] = reason
        rec["approval"] = {"decision": "declined", "by": by, "at": entry["t"], "reason": reason, "sig": entry["sig"]}
        store.advance(rec)                      # first the record, as in approve.write_yes(): a kill must never leave a
        try:                                    # signed no that is still installed; verify-log names a missing line
            log.add(store, entry, when=now)
        except OSError as e:
            out("zeus decline: %s is declined, but the signed line could not be written (%s)." % (rid, e))
            return 1
    out(queue.line(rec))
    return 0


def status(store, cfg, now=None):
    """The status document (docs/contract.md): deployed per repository, the queue, what is deploying, history."""
    now = now or queue.now_local()
    pending = queue.listing(store, now)
    running, cut = store.runs(now)
    ended = store.history()
    history = sorted(cut + [r for r in ended if not r.get("repeat")], key=lambda r: str(r.get("id")), reverse=True)
    deployed = {key: (store.deployed(key) or {}).get("deployed") for key in (cfg.repos if cfg else {})}
    return {"zeus": version(), "at": queue.stamp(now),
            "deployed": deployed,
            "queue": pending,
            "deploying": running,
            "history": history[:HISTORY],
            "repeat_count": len([r for r in ended if r.get("repeat")]),
            "line": status_line(deployed, pending)}


def status_line(deployed, pending):
    """One sentence for the Home page: what waits and what is live."""
    n = len(pending)
    parts = ["%d deploy%s waiting" % (n, "" if n == 1 else "s") if n else "nothing waiting"]
    for key, d in deployed.items():
        if d:
            parts.append("%s %s live" % (key.split("/")[-1], d.get("version") or (d.get("sha") or "")[:7]))
    return " · ".join(parts)


def text(doc):
    """status for the terminal."""
    lines = [doc["line"]]
    for r in doc["queue"]:
        lines.append("  waiting   " + queue.line(r))
    for r in doc["deploying"]:
        lines.append("  deploying " + queue.line(r))
    for key, d in doc["deployed"].items():
        lines.append("  live      %s: %s" % (key, "%s (%s) since %s" % (d.get("version"), (d.get("sha") or "")[:7], d.get("at"))
                                              if d else "nothing deployed by Zeus yet"))
    for r in doc["history"]:
        lines.append("  history   " + queue.line(r))
    n = doc["repeat_count"]
    if n:
        lines.append("  repeats   %d request%s for what was installed or waiting already" % (n, "" if n == 1 else "s"))
    return "\n".join(lines)


# ---- the command line ------------------------------------------------------------------------------------------------
def _config(args, name):
    cfg = config.check(getattr(args, "file", None))
    if cfg.errors:
        print("zeus %s: %s has %d error%s; run `zeus check-config`." % (name, config.short(cfg.path), len(cfg.errors),
                                                                        "" if len(cfg.errors) == 1 else "s"), file=sys.stderr)
        return None
    return cfg


def main_request(args):
    cfg = _config(args, "request")
    if cfg is None:
        return 1
    rec = request(queue.Store(), cfg, args.repo, out=print, again=args.again)
    return 0 if rec is not None and rec["state"] == queue.PENDING else 1


def main_decline(args):
    return decline(queue.Store(), args.id, args.reason, user=args.user, ip=args.ip, out=print)


def main_status(args):
    cfg = _config(args, "status")
    doc = status(queue.Store(), cfg)
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=1))
    else:
        print(text(doc))
    return 0 if cfg is not None else 1
