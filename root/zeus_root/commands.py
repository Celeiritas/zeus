"""The owner's commands at {{PC}}, through his own sudo line (design §16.10): keys, revoke, rebind, pause, resume and
verify-log. (`enroll` is in enroll.py.)

Each one that changes something takes lib/lock, says what it will do, and asks for a typed yes, except `pause` and
`resume`, which the owner can take back. The gate reads root's files at every request, so nothing is restarted.
"""
import ipaddress
from dataclasses import replace

from . import canon, config, logs, serve, state, webauthn
from .ctx import iso
from .enroll import NoSitting as Stop
from .enroll import _yes, plain

ACCEPTED = ("done", "stopped", "failed", "key-checked")
SIGNED_REASONS = ("expired", "used-nonce", "older-than-last", "counter", "be-changed", "list-changed")


def _row(k, titles):
    return "  %s  %-14s %-12s %-10s %s%s" % (
        k.ref, plain(k.node_name, 14), plain(k.label, 12), k.made[:10], titles.get(k.action, k.action),
        "  (revoked %s)" % k.revoked[:10] if k.revoked else "")


def _titles(ctx):
    try:
        return {a.id: a.title for a in config.load_actions(ctx)[0].values()}
    except (config.ListInvalid, OSError):           # a broken list must not stop a revoke
        return {}


def _keys(ctx):
    try:
        return config.load_keys(ctx)
    except config.KeysInvalid as e:
        raise Stop("keys.json does not read back: %s" % e) from None


def _save(ctx, keys, say):
    """keys.json is what counts; labels.json only tells Elaia what to show."""
    config.save_keys(ctx, keys)
    try:
        actions = config.load_actions(ctx)[0]
    except (config.ListInvalid, OSError):
        actions = {}
    try:
        config.save_labels(ctx, keys, actions)
    except OSError as e:
        say("Elaia's list of keys could not be written (%s), so it still shows the old one." % type(e).__name__)


def keys(ctx, args, say):
    """keys: every registered key, by its ref. No ids."""
    known, titles = _keys(ctx), _titles(ctx)
    if not known:
        say("No key is registered. Start with: sudo zeus-root enroll")
    for k in sorted(known.values(), key=lambda k: (k.revoked is not None, k.node_name, k.action, k.made)):
        say(_row(k, titles))
    return 0


def _matching(known, word):
    """The keys that are not revoked and that word names: a key ref, a device's name or its Tailscale id."""
    return [k for k in known.values() if k.revoked is None and word in (k.ref, k.node_name, k.node_id)]


def revoke(ctx, args, say):
    """revoke <key or device>: marks keys revoked, never deletes them, so verify-log can still find them. A device named by
    its name or id loses every key it has, also those registered under an older name; for one key by its ref the owner
    is asked about the rest of its device."""
    word, ids = args[0], set()

    def scope(known):
        """(the keys the word names, the others of the same devices). A device once meant stays meant by its id, whatever its
        name or its other keys do while the owner reads."""
        live = [k for k in known.values() if k.revoked is None]
        if word in known:
            named = [k for k in live if k.ref == word]
            devices = {k.node_id for k in named}
            return named, [k for k in live if k.node_id in devices and k.ref != word]
        ids.update(k.node_id for k in _matching(known, word))
        return [k for k in live if k.node_id in ids], []

    def seen(both):
        return [{(k.ref, k.node_id) for k in keys} for keys in both]
    while True:
        titles, (chosen, rest) = _titles(ctx), scope(_keys(ctx))
        if not chosen:
            raise Stop("no working key has that ref or device; `zeus-root keys` lists them")
        shown = seen((chosen, rest))
        say("This ends for good:")
        for k in chosen:
            say(_row(k, titles))
        if not _yes(ctx, "End %s?" % ("it" if len(chosen) == 1 else "these %d keys" % len(chosen))):
            raise Stop("you did not say yes, so nothing changed")
        if rest:
            say("The same device still has:")
            for k in rest:
                say(_row(k, titles))
            if _yes(ctx, "End these too? (Say yes when the phone is lost.)"):
                chosen, rest = chosen + rest, []
        with state.lock(ctx):
            known = _keys(ctx)                          # again: the owner took a moment to read
            if seen(scope(known)) == shown:
                for k in chosen:
                    known[k.ref] = replace(known[k.ref], revoked=iso(ctx, ctx.now()))
                _save(ctx, known, say)
                break
        say("The keys of that device changed meanwhile, so nothing was ended yet. Look again.")
    say("Ended: %s. The passkeys on the phone for these do nothing any more." % ", ".join(k.ref for k in chosen))
    if rest:
        say("STILL WORKING on that device: %s." % ", ".join(k.ref for k in rest))
    return 0


def rebind(ctx, args, say):
    """rebind <device> <address>: the same phone came back to the tailnet as a new device (its app was reinstalled), so
    its keys follow it to its new id. The login must be the same one."""
    word, titles = args[0], _titles(ctx)
    try:
        address = str(ipaddress.ip_address(args[1]))
    except ValueError:
        raise Stop("the second word is the phone's Tailscale address (the Tailscale app shows it)") from None
    chosen = _matching(_keys(ctx), word)
    if not chosen:
        raise Stop("no working key has that ref or device; `zeus-root keys` lists them")
    res = ctx.cmd([serve.TAILSCALE, "whois", "--json", address], serve.TIMEOUT_S)
    new = serve.device(res.out) if res.code == 0 else None
    if new is None:
        raise Stop("Tailscale knows no device of a person at that address")
    if {k.login for k in chosen} != {new.login}:
        raise Stop("that device belongs to another login, so its keys stay where they are; register it instead")
    olds = sorted({(k.node_name, k.node_id) for k in chosen})
    if len(olds) != 1:
        raise Stop("these keys belong to more than one device")
    if olds[0][1] == new.node_id:
        raise Stop("the keys belong to that device already")
    say("  old device  %s (%s)\n  new device  %s (%s)\n  login       %s\n  keys:" % (
        plain(olds[0][0]), plain(olds[0][1]), new.name, new.node_id, new.login))
    for k in chosen:
        say(_row(k, titles))
    if not _yes(ctx, "Is the new device the same phone, and in your hand?"):
        raise Stop("you did not say yes, so nothing changed")
    with state.lock(ctx):
        known = _keys(ctx)
        for k in chosen:
            if k.ref in known and known[k.ref].revoked is None:
                known[k.ref] = replace(known[k.ref], node_id=new.node_id, node_name=new.name)
        _save(ctx, known, say)
    say("Done. Run the Self-test's check of every key on the phone.")
    return 0


def pause(ctx, args, say):
    """pause: no root action starts until `resume`. A put-back still runs."""
    with state.lock(ctx):
        state.set_pause(ctx, None, "the owner")
    say("Paused until you run: sudo zeus-root resume. A change that waits for the phone is still put back.")
    return 0


def resume(ctx, args, say):
    """resume: ends any pause, the owner's or root's own."""
    with state.lock(ctx):
        until = state.pause_until(ctx)
        state.clear_pause(ctx)
    say("There was no pause." if until is None else "Root changes run again. After a flood of the inbox they pause again "
        "until an hour has passed since it.")
    return 0


def _needs_signature(line):
    """Whether root said, by writing this line as it is, that the phone's signature checked out."""
    if line.get("outcome") == "refused":
        return "challenge" in line or line.get("signed") is True or line.get("reason") in SIGNED_REASONS
    return "of" not in line


def _line_problem(line, known, runs):
    """What is wrong with one line of the run log, by itself and against the lines before it (runs: a set this fills)."""
    outcome, run = line.get("outcome"), line.get("run")
    if outcome == "refused":
        return _signature_problem(line, known) if _needs_signature(line) else None
    if "of" in line:                                      # an undo's own line: the phone never signed it
        good = outcome in ("undone", "failed") and isinstance(line["of"], str) and run == "u" + line["of"][1:]
        return None if good and "assertion" not in line else "is not the line of an undo"
    if outcome not in ACCEPTED:
        return "has an outcome root never writes"
    seen = (run, outcome, line.get("reach"))
    if seen in runs:
        return "says the same about the same run as an earlier line"
    runs.add(seen)
    return _signature_problem(line, known) or _action_problem(line)


def _signature_problem(line, known):
    try:
        ref, a = line["key"]["ref"], line["assertion"]
        client, auth, sig = (canon.b64u_decode(a[f]) for f in ("clientDataJSON", "authenticatorData", "signature"))
        challenge = canon.b64u_decode(canon.strict_loads(client)["challenge"]).hex()
        key = known.get(ref)
    except (KeyError, TypeError, canon.Malformed):
        return "has no whole signature"
    if key is None:
        return "was signed with a key that keys.json does not hold (%s)" % plain(ref, 16)
    if not webauthn.verify_sig(key.alg, key.spki, auth, client, sig):
        return "does not carry a good signature of its key"
    if line.get("action") not in (key.action, canon.CHECK_KEY):
        return "names another action than its key is for"
    if line.get("challenge", challenge) != challenge:
        return "names another challenge than the phone signed"
    return None


def _action_problem(line):
    """An accepted line names what the challenge was made of: made again from it, it must be the one the phone signed. So a
    check of a key cannot pass for a run, nor one run for another."""
    try:
        origin = canon.strict_loads(canon.b64u_decode(line["assertion"]["clientDataJSON"]))["origin"]
        made = canon.challenge(line["action"], line["params"], line["list"], line["nonce"], line["exp"], origin).hex()
        same = made == line["challenge"] and canon.run_id(line["nonce"]) == line["run"]
    except (KeyError, TypeError, canon.Malformed):
        return "does not name all that the phone signed"
    if (line["outcome"] == "key-checked") != (line["action"] == canon.CHECK_KEY):
        same = False
    return None if same else "is not what the phone signed"


def verify_log(ctx, args, say):
    """verify-log: the chain of the run log, and every signature in it again, against the registered keys (a revoked key
    still counts). 1 when something is wrong. What it cannot see, it says: lines cut off at the end, and what only root
    wrote (how a run ended, times, the lines of undos)."""
    known, problems, lines, signed, runs, last = _keys(ctx), list(logs.chain_problems(ctx)), 0, 0, set(), None
    for path, n, line, _ in logs.iter_run_lines(ctx):
        lines += 1
        if line is None:
            continue                                      # chain_problems names it
        last = line.get("t")
        why = _line_problem(line, known, runs)
        signed += why is None and _needs_signature(line)
        if why:
            problems.append("%s:%d: %s" % (path.name, n, why))
    for p in problems:
        say(p)
    say("%d lines, %d good signatures, %s." % (lines, signed, "%d problems" % len(problems) if problems else "no problem found"))
    say("The last line is from %s. Lines cut off after it would not show." % plain(last) if lines else "The log is empty. "
        "A log that was deleted looks the same.")
    return 1 if problems else 0
