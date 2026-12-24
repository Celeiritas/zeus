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


def _save(ctx, keys):
    config.save_keys(ctx, keys)
    try:
        config.save_labels(ctx, keys, config.load_actions(ctx)[0])
    except (config.ListInvalid, OSError):
        config.save_labels(ctx, keys, {})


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
    """revoke <key or device>: marks keys revoked, never deletes them, so verify-log can still find them."""
    titles, chosen = _titles(ctx), _matching(_keys(ctx), args[0])
    if not chosen:
        raise Stop("no working key has that ref or device; `zeus-root keys` lists them")
    say("This ends %d keys for good:" % len(chosen))
    for k in chosen:
        say(_row(k, titles))
    if not _yes(ctx, "End them?"):
        raise Stop("you did not say yes, so nothing changed")
    with state.lock(ctx):
        known = _keys(ctx)                          # again: the owner took a moment to read
        for k in chosen:
            if k.ref in known and known[k.ref].revoked is None:
                known[k.ref] = replace(known[k.ref], revoked=iso(ctx, ctx.now()))
        _save(ctx, known)
    say("Done. The passkeys on the phone do nothing any more; you can delete them there.")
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
        _save(ctx, known)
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


def _signed(line):
    """Whether root said, by writing this line as it is, that the phone's signature checked out."""
    if "of" in line or not isinstance(line.get("assertion"), dict):
        return "of" not in line and line.get("outcome") in ("done", "stopped", "failed", "key-checked")
    return line.get("outcome") != "refused" or "challenge" in line or line.get("signed") is True \
        or line.get("reason") in SIGNED_REASONS


def _signature_problem(line, known):
    try:
        ref, a = line["key"]["ref"], line["assertion"]
        client, auth, sig = (canon.b64u_decode(a[f]) for f in ("clientDataJSON", "authenticatorData", "signature"))
        challenge = canon.strict_loads(client)["challenge"]
        key = known.get(ref)
    except (KeyError, TypeError, canon.Malformed):
        return "has no whole signature"
    if key is None:
        return "was signed with a key that keys.json does not hold (%s)" % plain(ref, 16)
    if not webauthn.verify_sig(key.alg, key.spki, auth, client, sig):
        return "does not carry a good signature of its key"
    if line.get("action") not in (key.action, canon.CHECK_KEY):
        return "names another action than its key is for"
    if "challenge" in line and line["challenge"] != canon.b64u_decode(challenge).hex():
        return "names another challenge than the phone signed"
    return None


def verify_log(ctx, args, say):
    """verify-log: the chain of the run log, and every signature in it again, against the registered keys (a revoked key
    still counts). 1 when something is wrong. The last lines of the log could be cut off without a trace."""
    known, problems, lines, signed = _keys(ctx), list(logs.chain_problems(ctx)), 0, 0
    for path, n, line, _ in logs.iter_run_lines(ctx):
        lines += 1
        if line is not None and _signed(line):
            signed += 1
            why = _signature_problem(line, known)
            if why:
                problems.append("%s:%d: %s" % (path.name, n, why))
    for p in problems:
        say(p)
    say("%d lines, %d signatures checked, %s" % (lines, signed, "%d problems" % len(problems) if problems else "all good"))
    return 1 if problems else 0
