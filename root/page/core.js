// core.js - what the key page checks before it asks for a fingerprint (docs/design.md §16.4, docs/contract.md §8b, 8c).
//
// Pure functions: no screen, no network, no storage of its own, so tests/page/core.test.mjs runs them alone. The page comes
// from root's own folder; the gate only passes messages. So everything the gate says is checked here against what the page
// knows by itself: its own address, its own copy of the list, the clock, and what this phone signed before.

export const MAX_AHEAD_S = 240;          // root allows 180 s; the rest is for clocks that disagree
const NONCE = /^[A-Za-z0-9_-]{43}$/, REF = /^[0-9a-f]{16}$/, B64U = /^[A-Za-z0-9_-]+$/;

/** The page does not go on; `message` is one plain sentence for the owner. */
export class Stop extends Error {}

export function b64u(bytes) {
  let s = "";
  for (const b of new Uint8Array(bytes)) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function unb64u(text) {
  if (typeof text !== "string" || !B64U.test(text)) throw new Stop("Zeus sent something this page cannot read.");
  let bytes = null;
  try { bytes = Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0)); } catch { /* below */ }
  // atob takes several spellings of the same bytes; only one may pass, or a key would have several memories below
  if (bytes === null || b64u(bytes) !== text) throw new Stop("Zeus sent something this page cannot read.");
  return bytes;
}

/** Canonical JSON as root writes it: keys sorted, no spaces, ASCII only. */
export function canonical(x) {
  if (x === null || typeof x === "boolean") return JSON.stringify(x);
  if (typeof x === "number") {
    if (!Number.isSafeInteger(x)) throw new Stop("Zeus sent a number this page cannot read.");
    return String(x);
  }
  if (typeof x === "string") {
    return JSON.stringify(x).replace(/[\u007f-\uffff]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
  }
  if (Array.isArray(x)) return "[" + x.map(canonical).join(",") + "]";
  return "{" + Object.keys(x).sort().map((k) => canonical(k) + ":" + canonical(x[k])).join(",") + "}";
}

export const utf8 = (s) => new TextEncoder().encode(s);
export const sha256 = async (bytes) => new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
export const hex = (bytes) => [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");

export const keyRef = async (credentialId) => hex(await sha256(unb64u(credentialId))).slice(0, 16);
export const runId = async (nonce) => "r" + hex(await sha256(utf8("zeus-root/run\n" + nonce))).slice(0, 20);

export const challengeOf = (f) => sha256(utf8("zeus-root/v1\n" + canonical({
  action: f.action, exp: f.exp, list: f.list, nonce: f.nonce, origin: f.origin, params: f.params })));

/** The five check words of a registration (contract §8c); a key here also holds the user handle the gate gave for it. */
export async function checkWords(sitting, keys, words) {
  if (words.length !== 2048) throw new Stop("The word list of this page is not whole.");
  const rows = keys.map(({ action, alg, credentialId, publicKey, userId }) => ({ action, alg, credentialId, publicKey, userId }))
    .sort((a, b) => (a.action < b.action ? -1 : 1));
  const digest = await sha256(utf8("zeus-root/words/v1\n" + canonical({ sitting, keys: rows })));
  let bits = 0n;
  for (const b of digest) bits = (bits << 8n) | BigInt(b);
  return [0, 1, 2, 3, 4].map((i) => words[Number((bits >> BigInt(256 - 11 * (i + 1))) & 2047n)]);
}

/** What this phone signed last with each key: `get(id)` gives an exp or null, `set(id, exp)` keeps one. Both throw Stop
 * when the storage does not work: then nothing is signed, because an old try could not be told from a new one. */
export function expMemory(storage) {
  const name = (id) => "zeus-root/exp/" + id;
  const broken = () => new Stop("This page cannot use the phone's storage, so it signs nothing. "
    + "Open it in a normal Chrome window, not a private one.");
  return {
    get(id) {
      let v;
      try { v = storage.getItem(name(id)); } catch { throw broken(); }
      if (v === null) return null;
      if (!/^[0-9]{1,16}$/.test(v)) throw broken();
      return Number(v);
    },
    set(id, exp) {
      try {
        storage.setItem(name(id), String(exp));
        if (storage.getItem(name(id)) !== String(exp)) throw new Error("not kept");
      } catch { throw broken(); }
    },
  };
}

/**
 * Check the gate's answer to `begin` and return what to hand to navigator.credentials.get. Nothing the gate says is
 * signed unless it is exactly what this page asked for. The new exp is written before this returns, so before any
 * signature exists.
 *   mine: { action, params, listSha, origin, host }   now: seconds by this phone's clock   memory: expMemory(...)
 */
export async function toSign(answer, mine, now, memory) {
  const wrong = (what) => new Stop("Zeus answered with something else than you asked for (" + what
    + "), so nothing was signed. Nothing ran.");
  if (answer === null || typeof answer !== "object") throw wrong("no answer");
  if (answer.origin !== mine.origin || answer.rpId !== mine.host) throw wrong("the address");
  if (answer.list !== mine.listSha) {
    throw new Stop("The list of actions changed since this page was opened. Close it and open it again. Nothing ran.");
  }
  if (typeof answer.nonce !== "string" || !NONCE.test(answer.nonce)) throw wrong("the number of the try");
  if (!Number.isSafeInteger(answer.exp)) throw wrong("the time");
  if (answer.userVerification !== "required") throw wrong("the fingerprint");
  const offered = Array.isArray(answer.allowCredentials) ? answer.allowCredentials : [];
  if (!offered.length || !offered.every((c) => c && c.type === "public-key" && typeof c.id === "string" && B64U.test(c.id))) {
    throw wrong("the keys");             // never an empty list: the phone would then offer any passkey of this host
  }
  const ids = offered.map((c) => ({ type: "public-key", id: unb64u(c.id) }));
  const challenge = await challengeOf({ action: mine.action, params: mine.params, list: mine.listSha,
    nonce: answer.nonce, exp: answer.exp, origin: mine.origin });
  if (answer.challenge !== b64u(challenge)) throw wrong("what to sign");
  if (answer.exp <= now || answer.exp > now + MAX_AHEAD_S) {
    throw new Stop("The clocks of this phone and the server do not agree, so nothing was signed. Nothing ran.");
  }
  for (const c of offered) {
    const last = memory.get(c.id);
    if (last !== null && answer.exp <= last) {
      throw new Stop("Zeus sent an older try than the last one, so nothing was signed. Wait a minute and try again. Nothing ran.");
    }
  }
  for (const c of offered) memory.set(c.id, answer.exp);
  return { challenge, rpId: mine.host, userVerification: "required", timeout: 60000,
    allowCredentials: ids };
}

/** The last tries of this phone, newest first: a check-in needs the nonce of its run. */
export function tries(storage) {
  const NAME = "zeus-root/tries", KEEP = 20;
  const all = () => {
    try {
      const list = JSON.parse(storage.getItem(NAME) || "[]");
      return Array.isArray(list) ? list.filter((t) => t && NONCE.test(t.nonce) && typeof t.run === "string") : [];
    } catch { return []; }
  };
  return {
    keep(t) {
      try {
        const list = JSON.stringify([t, ...all().filter((o) => o.nonce !== t.nonce)].slice(0, KEEP));
        storage.setItem(NAME, list);
        if (storage.getItem(NAME) !== list) throw new Error("not kept");
      } catch {
        throw new Stop("This page cannot use the phone's storage, so it could not check in later. Nothing ran.");
      }
    },
    /** The tries that were signed, so perhaps handed over, and that have no end yet; newest first, younger than an hour. One
     * without a signature never left the phone, and hides none that did. */
    pending: (now) => all().filter((t) => t.ref && !t.over && Number.isFinite(t.t) && Math.abs(now - t.t) < 3600),
    /** It has an end, or Zeus does not know it. */
    over(run) { try { storage.setItem(NAME, JSON.stringify(all().map((t) => (t.run === run ? { ...t, over: true } : t)))); } catch { /* asked again */ } },
    actionOf: (run) => (all().find((t) => t.run === run) || {}).action || null,
    /** Which key signed it: known only after the fingerprint, and written before the try leaves the phone. */
    signed(run, ref) {
      try { storage.setItem(NAME, JSON.stringify(all().map((t) => (t.run === run ? { ...t, ref } : t)))); } catch { /* only a help */ }
    },
    keyOf: (run) => (all().find((t) => t.run === run) || {}).ref || null,
    nonceOf: (run) => (all().find((t) => t.run === run) || {}).nonce || null,
  };
}

/** The keys this phone made, for the check of every key: [{ ref, action }]. A help for the owner, nothing more. */
export function keyList(storage) {
  const NAME = "zeus-root/keys";
  return {
    all() {
      try {
        const list = JSON.parse(storage.getItem(NAME) || "[]");
        return Array.isArray(list) ? list.filter((k) => k && REF.test(k.ref) && typeof k.action === "string") : [];
      } catch { return []; }
    },
    set(list) { try { storage.setItem(NAME, JSON.stringify(list)); } catch { /* only a help */ } },
  };
}

/** Every sentence the gate refuses with (root/zeus_root_gate/refusal.py; a test compares the two). The page shows these and no
 * other: a gate that was taken over would write its own instructions there, with words to type at the PC. */
const REFUSALS = new Set([
  "This address answers only the key page.",
  "Zeus is busy; try again in a moment.",
  "The request could not be read.",
  "Only POST is allowed.",
  "There is nothing at this address.",
  "A request needs its length; a chunked body is refused.",
  "A request needs exactly one length.",
  "The request is too big.",
  "Only JSON is accepted.",
  "Too many requests at once from this device; try again in a moment.",
  "The request was not in the expected shape.",
  "Zeus could not tell which device and login this is.",
  "This login may not use the key page.",
  "Too many tries; wait a few minutes.",
  "Root's settings could not be read. Look at the last runs before you try again.",
  "This action is not on the list. Nothing ran.",
  "This key is not registered for this device. Nothing ran.",
  "A game is running; try after the game. Nothing ran.",
  "Zeus does not know this try of this device. Look at the last runs before you start again.",
  "This try took too long. Look at the last runs before you start again.",
  "This key was not offered for this try. Nothing ran.",
  "Root has not taken the earlier tries yet; wait a moment.",
  "This device started no such run.",
  "No registration is open. Start at the PC.",
  "Too many registration tries; start again at the PC.",
  "Something went wrong in the gate. Try again.",
]);
export const refusal = (status, msg) => (REFUSALS.has(msg) ? msg : "Zeus said no (" + (Number.isInteger(status) ? status : 0) + ").");

/** Every sentence root ends a run with (runner.py, webauthn.py, serve.py, reach.py; a test compares them). They come through the
 * gate, so the page shows one only when it is word for word one of these, with the title from the page's own list. */
const SENTENCES = [
  "Another root change was running, so this one did not start. Nothing ran; try again.",
  "Changes are paused for now. Nothing ran. To end the pause, run at the PC: sudo zeus-root resume",
  "{title} ran too recently or too often today. Nothing ran.",
  "A game is running, so {title} did not start. Nothing ran.",
  "The script of {title} changed since the list was made. Nothing ran.",
  "Root's own files break the ownership or mode rules. Nothing ran.",
  "This action is not on the list. Nothing ran.",
  "The request was not in the expected shape. Nothing ran.",
  "Tailscale's settings for the key page changed, so Zeus refused. Nothing ran.",
  "A Tailscale operator is set on the server, so Zeus refused. Nothing ran.",
  "Tailscale lets another account fetch the server's certificate, so Zeus refused. Nothing ran.",
  "Zeus could not read Tailscale's settings for the key page, so it refused. Nothing ran.",
  "This key is not registered here. Nothing ran.",
  "This key was removed. Nothing ran.",
  "This key belongs to another action. Nothing ran.",
  "This key's user does not match its registration. Nothing ran.",
  "This key is registered to another device. Nothing ran.",
  "What the phone signed is not what Zeus asked for. Nothing ran.",
  "The request did not come from the key page. Nothing ran.",
  "The key page was opened inside another page. Nothing ran.",
  "The phone did not confirm your fingerprint or screen lock. Nothing ran.",
  "The signature did not check out. Nothing ran.",
  "This key's counter did not go up, so it may have been copied. Nothing ran.",
  "This key's backup setting changed since it was registered, so it may have been copied. Nothing ran.",
  "The request was too old or dated ahead; try again. Nothing ran.",
  "This request was already answered once. Nothing ran again.",
  "A newer request signed with this key was already accepted, so this older one was not. Nothing ran.",
  "The list of actions changed after you tapped; open it again. Nothing ran.",
  "{title} stopped before it changed anything.",
  "{title} failed after it changed something, and it was put back.",
  "{title} failed after it changed something, and putting it back failed too.",
  "{title} did not start, because its put-back could not be prepared. Nothing ran.",
  "{title} did not start, because its log could not be written. Nothing ran.",
  "{title}: the service did not come back up",
  "{title} failed, and its undo failed too",
  "This key checked out. Nothing ran.",
  "Root stopped while {title} ran, so it may be half done; nothing was put back.",
  "Root stopped while {title} ran, so it may be half done; it will be put back.",
  "Zeus refused 3 tries; root changes are paused for an hour",
  "{title}: the service did not come back up.",
  "{title} was put back: your phone did not check in.",
  "{title} was put back: your phone did not check in (after a restart).",
  "{title} was put back: your phone did not check in (after {n} minutes of game).",
  "{title} was put back: root stopped before it was finished.",
  "{title} could not be put back after your phone did not check in: its undo failed.",
  "{title} could not be put back after your phone did not check in (after a restart): its undo failed.",
  "{title} could not be put back after your phone did not check in (after {n} minutes of game): its undo failed.",
  "{title} could not be put back after root stopped before it was finished: its undo failed.",
  "{title} was followed by a newer run, so it is not put back.",
];
const plain = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
export function sentence(text, title) {
  if (typeof text !== "string" || !title) return "";
  return SENTENCES.some((s) => new RegExp("^" + s.split(/(\{title\}|\{n\})/).map((p) => (p === "{title}" ? plain(title) : p === "{n}" ? "[0-9]{1,3}" : plain(p))).join("") + "$").test(text)) ? text : "";
}

/** How far a script is: [step, of] as whole numbers, or nothing. Its words stay on the server. */
export const progress = (steps) => (Array.isArray(steps) ? steps : []).filter((x) => Array.isArray(x) && Number.isInteger(x[0])
  && Number.isInteger(x[1]) && x[0] > 0 && x[0] <= x[1] && x[1] < 100).map(([n, of]) => [n, of]);

/** The five words of a registration that may still wait at the PC, for an hour: the page can be reloaded meanwhile. */
export function shownWords(storage) {
  const NAME = "zeus-root/words";
  return {
    get(now) {
      try {
        const x = JSON.parse(storage.getItem(NAME));
        return x && Array.isArray(x.words) && x.words.length === 5 && x.words.every((w) => /^[a-z]{1,12}$/.test(w))
          && Math.abs(now - x.t) < 3600 ? x.words : null;
      } catch { return null; }
    },
    /** refs: the keys they were made from; sitting: the registration they were made for. */
    keep(words, refs, now, sitting) { try { storage.setItem(NAME, JSON.stringify({ words, refs, sitting, t: now })); } catch { /* they stay on screen */ } },
    /** Were keys sent for this very registration already? Then the PC may have them, and others would only confuse it. */
    sentFor(sitting) { try { return JSON.parse(storage.getItem(NAME)).sitting === sitting; } catch { return false; } },
    drop() { try { storage.removeItem(NAME); } catch { /* an hour ends it */ } },
    /** A signature of the key `ref` was accepted: when it is one of theirs, the PC took them. An older key proves nothing. */
    proven(ref) { try { if (JSON.parse(storage.getItem(NAME)).refs.includes(ref)) storage.removeItem(NAME); } catch { /* an hour ends it */ } },
  };
}

/**
 * When may the button be pressed? Its words must have been on screen for a second, whole; and for a second again after the
 * page was hidden or lost focus. A press that began before that does not count, so a tap meant for something else that was
 * on screen a moment ago starts nothing. Times are milliseconds of any steady clock.
 */
export class Guard {
  constructor(waitMs = 1000) { this.wait = waitMs; this.since = null; this.pressed = null; }
  /** Call often: ok = the page is visible, has the focus and every word was seen. */
  look(ok, now) { if (!ok) this.since = null; else if (this.since === null) this.since = now; }
  ready(now) { return this.since !== null && now - this.since >= this.wait; }
  press(now) { this.pressed = now; }
  /** A click at `now`: true when it counts. A click without a press before it (a screen reader) began now. */
  click(now) {
    const began = this.pressed === null ? now : this.pressed;
    this.pressed = null;
    return this.ready(now) && this.ready(began);
  }
}
