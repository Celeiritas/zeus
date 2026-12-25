"""zeus-root enroll: registering the phone's keys, at the terminal of {{PC}} (design §16.11, contract §8c).

A key carries no maker's proof, so what locks a sitting is: the page comes from root's own folder; the pairing code is
shown only in this terminal; every key signs this sitting's random bytes; the owner says yes to the device, and types
the five words the phone shows. Everything in enrol/ was written by the gate and is treated as hostile, like the inbox. Nothing
is written to keys.json, owners.json or labels.json before both answers.

lib/lock is held only while root reads the folder or writes its files, never while it waits for the phone or the
owner: a put-back that comes due meanwhile runs on time. lib/enroll-lock keeps two sittings apart.
"""
import contextlib
import hashlib
import hmac
import ipaddress
import itertools
import os
import secrets
import time
from dataclasses import replace
from typing import NamedTuple

from . import canon, config, runner, serve, state, take, webauthn, words
from .ctx import iso
from .webauthn import Refusal

WINDOW_S = 600
POLL_S = 1
SOME = 25                                     # entries of enrol/ looked at in one go (the gate stops at 20)
PER_DEVICE, IN_ALL = 5, 15                    # the gate counts too, but root does not take its word
WINDOW_FILE = "enrol-window.json"
ENROLL_LOCK = "enroll-lock"
WORD_TRIES = 3
SUBMISSION = {"type": str, "sitting": str, "code": str, "label": str, "keys": list, "seen": dict}
KEY = {"action": str, "credentialId": str, "publicKey": str, "alg": int, "clientDataJSON": str,
       "authenticatorData": str}


class NoSitting(Exception):
    """The sitting ends here and nothing was registered; the message is for the owner."""


class Bad(Exception):
    """One submission root does not take; the sitting goes on. The message is root's own, never the sender's text."""


class Submission(NamedTuple):
    login: str
    node: str
    node_id: str
    label: str
    keys: list          # config.Key, without check words and date
    rows: list          # the same keys as the page sent them, with root's user handles, for the words


def plain(text, limit=64):
    """Text from the phone or the gate, safe to show in a terminal: printable ASCII only, cut to a length."""
    return "".join(c if " " <= c <= "~" else "?" for c in str(text))[:limit]


# --- one key -------------------------------------------------------------------------------------------------------

def cose(alg, spki):
    """The one CBOR spelling (CTAP2's canonical form) of a public key, built from its SPKI: root compares bytes and never
    parses CBOR."""
    nums = webauthn._public_key(alg, spki).public_numbers()
    if alg == webauthn.ES256:
        return (b"\xa5\x01\x02\x03\x26\x20\x01\x21\x58\x20" + nums.x.to_bytes(32, "big") + b"\x22\x58\x20"
                + nums.y.to_bytes(32, "big"))
    n = nums.n.to_bytes((nums.n.bit_length() + 7) // 8, "big")
    e = nums.e.to_bytes((nums.e.bit_length() + 7) // 8, "big")
    return (b"\xa4\x01\x03\x03\x39\x01\x00\x20\x59" + len(n).to_bytes(2, "big") + n + b"\x21"
            + bytes([0x40 + len(e)]) + e)


def check_key(row, sitting, cfg, user):
    """A registered key from one row of a submission, or Bad: made for this sitting on the key page itself, with the
    fingerprint, and its public key, id and flags those the phone's authenticator wrote. By position, no CBOR."""
    try:
        canon.require(row, KEY)
        cid, spki = canon.b64u_decode(row["credentialId"]), canon.b64u_decode(row["publicKey"])
        client = webauthn.parse_client(canon.b64u_decode(row["clientDataJSON"]), "webauthn.create")
        auth = canon.b64u_decode(row["authenticatorData"])
    except canon.Malformed:
        raise Bad("a key does not have the expected shape") from None
    except Refusal:
        raise Bad("a key was not made by a registration") from None
    if client["challenge"] != sitting:
        raise Bad("a key was not made in this sitting")
    if client["origin"] != cfg.origin or client.get("crossOrigin") or "topOrigin" in client:
        raise Bad("a key was not made on the key page")
    if row["alg"] not in config.ALGS or not webauthn.key_fits(row["alg"], spki):
        raise Bad("a public key does not load")
    head = 32 + 1 + 4 + 16 + 2
    if len(auth) < head or not 1 <= len(cid) <= 1023 or auth[:32] != hashlib.sha256(cfg.rp_id.encode()).digest():
        raise Bad("a key belongs to another address")
    flags = auth[32]
    if not flags & webauthn.FLAG_AT or not flags & webauthn.FLAG_UP or not flags & webauthn.FLAG_UV:
        raise Bad("a key was made without the fingerprint")
    if flags & webauthn.FLAG_BS and not flags & webauthn.FLAG_BE:
        raise Bad("a key's flags contradict each other")
    rest = cid + cose(row["alg"], spki)
    if int.from_bytes(auth[head - 2:head], "big") != len(cid) or auth[head:head + len(rest)] != rest or (
            len(auth) != head + len(rest) and not flags & webauthn.FLAG_ED):
        raise Bad("a public key is not the one the phone made")
    return config.Key(id=cid, ref=canon.key_ref(cid), action=row["action"], user=user, node_id="", node_name="",
                      login="", alg=row["alg"], spki=spki, be=bool(flags & webauthn.FLAG_BE),
                      claim="synced" if flags & webauthn.FLAG_BS else "device", words="", label="", made="",
                      revoked=None)


def check_submission(ctx, sub, sitting, code, users, cfg, known):
    """A parsed submission as a Submission, or Bad. users: action -> user handle; known: the refs already registered."""
    seen = sub["seen"]
    if sub["sitting"] != sitting:
        raise Bad("it belongs to another sitting")
    if not hmac.compare_digest(sub["code"].encode("utf-8", "replace"), code.encode()):
        raise Bad("the pairing code is wrong")
    if not config.LOGIN_RE.fullmatch(seen["login"]) or not config.NODE_ID_RE.fullmatch(seen["node_id"]):
        raise Bad("the login or the device is not readable")
    try:                       # who that is, root asks Tailscale itself: the gate's word would bind the keys to any device
        address = str(ipaddress.ip_address(seen["ip"]))
    except ValueError:
        raise Bad("its address is not readable") from None
    res = ctx.cmd([serve.TAILSCALE, "whois", "--json", address], serve.TIMEOUT_S)
    if (serve.device(res.out) if res.code == 0 else None) != serve.Device(seen["node"], seen["node_id"], seen["login"]):
        raise Bad("Tailscale does not know that device and login at its address")
    label = sub["label"].strip()
    if not 1 <= len(label) <= 40 or not label.isprintable():
        raise Bad("the label is empty, too long or not readable")
    if not all(isinstance(k, dict) for k in sub["keys"]) or sorted(str(k.get("action")) for k in sub["keys"]) != sorted(users):
        raise Bad("it does not hold one key for every action")
    keys = [replace(check_key(k, sitting, cfg, users[k["action"]]), node_id=seen["node_id"], login=seen["login"],
                    node_name=plain(seen["node"]), label=label) for k in sub["keys"]]
    refs = [k.ref for k in keys]
    if len(set(refs)) != len(refs) or set(refs) & set(known):
        raise Bad("a key is there twice or is registered already")
    return Submission(seen["login"], plain(seen["node"]), seen["node_id"], label, keys,
                      [dict(k, userId=canon.b64u_encode(users[k["action"]])) for k in sub["keys"]])


# --- the folder ----------------------------------------------------------------------------------------------------

def _some(ctx):
    """Up to SOME entries of enrol/, moved into work/; the caller holds lib/lock. Never the whole folder: a gate that was
    taken over could fill it faster than root empties it, and root's lock would never be free for a put-back."""
    out = []
    with os.scandir(ctx.run / "enrol") as it:
        names = [e.name for e in itertools.islice(it, SOME)]
    for i, name in enumerate(names):
        dest = ctx.run / "work" / ("enrol-%03d-%s" % (i, os.urandom(8).hex()))
        try:
            os.rename(ctx.run / "enrol" / name, dest)
        except FileNotFoundError:
            continue
        out.append(dest)
    return out


def clear(ctx):
    """One pass that sets what lies in enrol/ aside unopened. False when there is more than one pass can take."""
    with state.lock(ctx):
        for path in _some(ctx):
            take.quarantine_unopened(ctx, path)
        with os.scandir(ctx.run / "enrol") as it:
            return next(it, None) is None


def read(ctx):
    """What lies in enrol/ (at most SOME entries), each as its strict object, or None for an entry that is none: a link, a
    pipe, garbage. Taken out and read under lib/lock, so a runner that starts meanwhile never finds one in work/."""
    out = []
    with state.lock(ctx):
        for path in _some(ctx):
            data = take.open_entry(ctx, path)
            if isinstance(data, take.Bad):
                take.quarantine_unopened(ctx, path)
                out.append(None)
                continue
            try:
                obj = canon.require(canon.strict_loads(data), SUBMISSION)
                canon.require(obj["seen"], webauthn.SEEN_SCHEMA)
                out.append(obj if obj["type"] == "enrol" else None)
            except canon.Malformed:
                out.append(None)
            os.unlink(path)
    return out


# --- the sitting ---------------------------------------------------------------------------------------------------

def _loaded(ctx):
    """Root's files and Serve's mapping as they must be, now: a changed mapping or a Tailscale operator could put
    another page at the key page's address, and that page could slip in its own key."""
    loaded, problem = runner.load_or_problem(ctx)
    if problem is not None:
        raise NoSitting("root's own files are not in order: " + problem)
    reason = serve.problem(ctx, loaded.cfg)
    if reason is not None:
        raise NoSitting(serve.REASONS[reason].replace(" Nothing ran.", ""))
    return loaded


def _wait(ctx, say, sitting, code, users, loaded, owners):
    """The first submission root takes, within the window; Bad ones are counted and named."""
    tries, wall_end, end = {}, ctx.now() + WINDOW_S, time.monotonic() + WINDOW_S
    while ctx.now() < wall_end and time.monotonic() < end:
        for sub in read(ctx):
            node = sub["seen"]["node_id"] if sub else ""
            tries[node] = tries.get(node, 0) + 1
            if sum(tries.values()) > IN_ALL:
                raise NoSitting("too many tries, so the registration is closed")
            if tries[node] > PER_DEVICE:
                continue
            try:
                if sub is None:
                    raise Bad("it does not have the expected shape")
                got = check_submission(ctx, sub, sitting, code, users, loaded.cfg, loaded.keys)
                if owners and got.login not in owners:
                    raise Bad("its login is not an owner")
                return got
            except Bad as e:
                say("A try was refused: %s." % e)                  # nothing of the sender's: see _typed
        time.sleep(POLL_S)
    raise NoSitting("ten minutes passed, so the registration is closed")


def _yes(ctx, question):
    return ctx.ask(question + " Type yes: ").strip().lower() == "yes"


def _typed(ctx, check, say):
    """The words of the phone, typed here. This terminal never shows root's own, so nobody can agree without looking at
    the phone. Nor does it show, before this, any text the gate or the phone may choose (the name of the phone, who sent a
    refused try): a gate that slipped in its own keys can work root's words out, and would have them printed there.
    Three tries, for slips; a line that is not five words is none. Capitals, commas and extra spaces do not matter."""
    left = WORD_TRIES
    while True:
        got = ctx.ask("Type the five words the phone shows, all on one line, then press Enter: ").lower().replace(",", " ").split()
        if got == check:
            return True
        if len(got) != len(check):
            say("That was not five words. Type all five on one line, with spaces between them.")
            continue
        left -= 1
        if not left:
            return False
        say("These words did not match. Look at the phone and type them again; %s." % (
            "one try is left" if left == 1 else "%d tries are left" % left))


def enroll(ctx, wanted, say):
    """`zeus-root enroll [<action> ...]`: one key for every action of the list, or for the ones named. Returns 0 when
    they are registered; raises NoSitting, ctx.NoTerminal or state.Busy otherwise, with nothing written."""
    lock = state._flock(ctx, ENROLL_LOCK, "another registration is open", wait_s=0)
    try:
        return _sitting(ctx, wanted, say)
    finally:
        os.close(lock)


def _sitting(ctx, wanted, say):
    loaded = _loaded(ctx)
    unknown = [a for a in wanted if a not in loaded.actions]
    if unknown:
        raise NoSitting("not on the list: " + ", ".join(plain(a) for a in unknown))
    actions = [a for a in loaded.actions if a in wanted or not wanted]
    ctx.ask("This registers a phone for: %s.\nHave the phone in your hand, then press Enter to open the registration "
            "for 10 minutes: " % ", ".join(loaded.actions[a].title for a in actions))
    sitting, code = canon.b64u_encode(secrets.token_bytes(32)), "%06d" % secrets.randbelow(10 ** 6)
    users = {a: secrets.token_bytes(32) for a in actions}
    owners = config.load_owners(ctx)
    path = ctx.run / WINDOW_FILE
    try:
        if not clear(ctx):
            raise NoSitting("the gate keeps filling its folder, so something is wrong with it. Do not register now; look at "
                            "`systemctl status zeus-root-gate`")
        with state.lock(ctx):
            state.write_file(path, canon.canonical({
                "sitting": sitting, "until": int(ctx.now()) + WINDOW_S,
                "actions": [{"action": a, "userId": canon.b64u_encode(users[a])} for a in actions]}) + b"\n", 0o640,
                (ctx.root_uid, ctx.gate_gid))
        say("On the phone, open Chrome and type this address yourself:\n\n    %s\n\nThe pairing code is\n\n    %s %s\n"
            % (loaded.cfg.origin, code[:3], code[3:]))
        got = _wait(ctx, say, sitting, code, users, loaded, owners)
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        with contextlib.suppress(state.Busy):                       # the next sitting clears it too
            clear(ctx)
    return _confirm(ctx, got, sitting, loaded, say)


def _confirm(ctx, got, sitting, loaded, say):
    check = words.check_words(sitting, got.rows)
    # Tailscale's words, but somebody chose the name; and the label goes into labels.json, which everyone can read
    if sum(w in " ".join((got.node, got.login, got.label)).lower() for w in check) >= 3:
        raise NoSitting("the name of that device, or the one typed on the phone, repeats the secret words of this registration, so somebody is tampering. "
                        "Stop until you know which device it is")
    where = {k.claim for k in got.keys}
    many = "%d key%s" % (len(got.keys), "" if len(got.keys) == 1 else "s")
    say("\nThe phone sent %s:\n  device   %s (%s)\n  login    %s\n  keys for %s\n  saved    %s (the phone "
        "says so; the server cannot check it)\n" % (
            many, got.node, plain(got.node_id), got.login,
            ", ".join(loaded.actions[k.action].title for k in got.keys),
            "in the phone's password manager" if where == {"synced"} else "on the phone only" if where == {"device"}
            else "some in the password manager, some on the phone only"))
    if not _yes(ctx, "Is this your phone, your login and %s %s?" % ("this" if len(got.keys) == 1 else "these", many)):
        raise NoSitting("you did not say yes")
    if not _typed(ctx, check, say):
        raise NoSitting("the words did not match three times. Mistyped? Then run `zeus-root enroll` again. Typed exactly what "
                        "the phone shows? Then a key was changed on its way: stop until you know why")
    _write(ctx, got, " ".join(check), loaded)
    old = [k for k in loaded.keys.values() if k.revoked is None and k.action in {g.action for g in got.keys}]
    say("Registered, with the name %s. Now run the Self-test on the phone, and its check of every key. "
        "Then add the page to the home screen: Chrome's menu, Add to Home screen." % plain(got.label, 40))
    if old:
        say("Older keys for the same actions still work: %s. `zeus-root keys` lists them, `zeus-root revoke <key>` ends "
            "one." % ", ".join(k.ref for k in old))
    return 0


def _write(ctx, got, check, before):
    """Both answers are in: look at everything once more, then write. The files may have changed while the owner read."""
    with state.lock(ctx):
        now = _loaded(ctx)
        if now.cfg != before.cfg or any(k.action not in now.actions for k in got.keys):
            raise NoSitting("root's settings changed meanwhile; start again")
        owners, made = config.load_owners(ctx), iso(ctx, ctx.now())
        if owners and got.login not in owners:
            raise NoSitting("the login is not an owner any more")
        keys = dict(now.keys)
        for k in got.keys:
            keys[k.ref] = replace(k, words=check, made=made)
        config.save_keys(ctx, keys)
        try:
            if not owners:
                config.save_owners(ctx, [got.login])
            config.save_labels(ctx, keys, now.actions)
        except OSError as e:
            raise NoSitting("the keys are registered, but not everything could be written (%s). Make room, then run "
                            "`zeus-root enroll` again; `zeus-root keys` lists what is there" % type(e).__name__) from None
