// page.js - the screens of the key page (docs/design.md §16.4 steps 2 to 4 and 8, §16.11). What may be signed is decided in
// core.js; this file asks, shows and waits. Everything shown goes through textContent, whoever wrote it.
import * as core from "./core.js";
const { Stop } = core;

const START = location.href;                              // read once: the page never follows an address that changes
const WANTED = decodeURIComponentSafe(location.hash.slice(1));
const HOST = location.hostname, ORIGIN = location.origin;
const POLL_MS = 1000, CALL_MS = 8000, SILENT_MS = 4000;
const main = document.getElementById("main"), live = document.getElementById("live");
const memory = core.expMemory(storageOrThrower());
const tries = core.tries(storageOrThrower()), myKeys = core.keyList(storageOrThrower()),
  five = core.shownWords(storageOrThrower());
let list = null;                                          // { sha, actions: Map }
let view = 0;                                             // goes up with every screen: a timer of an older one stops
let dead = false;
let handed = 0;                                           // how many signed tries are on their way or followed: the page stays with them

function storageOrThrower() {
  try { return window.localStorage; } catch {
    const no = () => { throw new Error("no storage"); };
    return { getItem: no, setItem: no };
  }
}
function decodeURIComponentSafe(s) { try { return decodeURIComponent(s); } catch { return "?"; } }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const now = () => Date.now() / 1000;

// --- building screens ------------------------------------------------------------------------------------------------

function h(tag, props = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined) e.setAttribute(k, v);
  }
  e.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return e;
}

const ICONS = { check: "M5 12.5l4.5 4.5L19 7.5", cross: "M6 6l12 12M18 6L6 18", clock: "M12 7v5l3 2M12 3a9 9 0 1 0 0 18a9 9 0 0 0 0-18",
  back: "M9 7l-5 5l5 5M4 12h11a5 5 0 0 1 0 10", stop: "M8 3h8l5 5v8l-5 5H8l-5-5V8zM8 12h8", warn: "M12 4L2.5 20h19zM12 10v4M12 17v.5",
  lock: "M6 11h12v9H6zM8.5 11V8a3.5 3.5 0 0 1 7 0v3", unlock: "M6 11h12v9H6zM8.5 11V8a3.5 3.5 0 0 1 6.8-1.2",
  bluetooth: "M7 7l10 10l-5 4V3l5 4L7 17", globe: "M12 3a9 9 0 1 0 0 18a9 9 0 0 0 0-18M3 12h18M12 3c5 5 5 13 0 18c-5-5-5-13 0-18",
  key: "M8 8a4 4 0 1 0 0 8a4 4 0 0 0 0-8M12 12h9v4M17 12v3", gear: "M12 8a4 4 0 1 0 0 8a4 4 0 0 0 0-8M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2" };
function icon(name) {
  const NS = "http://www.w3.org/2000/svg", s = document.createElementNS(NS, "svg"), p = document.createElementNS(NS, "path");
  s.setAttribute("viewBox", "0 0 24 24");
  s.setAttribute("aria-hidden", "true");
  p.setAttribute("d", ICONS[name] || ICONS.gear);
  s.append(p);
  return s;
}

/** A new screen: its heading gets the focus, so a screen reader starts there and the keyboard goes on from there. */
function show(title, ...children) {
  if (dead) return ++view;
  view += 1;
  main.replaceChildren(typeof title === "string" ? h("h1", { tabindex: "-1" }, title) : title, ...children.flat(Infinity).filter(Boolean));
  document.title = main.querySelector("h1").textContent + " · Zeus";
  live.textContent = "";
  window.scrollTo(0, 0);
  main.querySelector("h1").focus({ preventScroll: true });
  return view;
}
const say = (text) => { if (live.textContent !== text) live.textContent = text; };
const button = (text, onclick, cls = "", ic = null) => h("button", { type: "button", class: cls, onclick }, ic && icon(ic), text);
const stateHead = (kind, ic, word) => h("h1", { tabindex: "-1", class: "state " + kind }, icon(ic), h("span", { class: "word" }, word));
const homeButton = (go = () => home()) => button("Back to the list", go, "", "back");
const time = (iso) => { const d = new Date(iso); return isNaN(d) ? "" : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }); };
const day = (iso) => { const d = new Date(iso); return isNaN(d) ? "" : d.toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }); };

/** The page ends: nothing on it can be pressed any more. */
function end(word, why, again = true) {
  show(stateHead("bad", "stop", word), h("p", {}, why), again && button("Open it again", () => location.reload(), "main"));
  dead = true;
}

// --- talking to the gate ---------------------------------------------------------------------------------------------

/** No answer at all (the server is off, or the phone is cut off). */
class Silent extends Error {}
/** The gate said no; `message` is its sentence. */
class Refused extends Error { constructor(status, msg) { super(msg); this.status = status; } }

async function call(name, body) {
  let status, obj;
  try {
    const r = await fetch("/api/" + name, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), credentials: "omit", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(CALL_MS) });
    status = r.status;
    obj = await r.json();
  } catch { throw new Silent(); }
  if (status === 200) return obj;
  if (obj && typeof obj.msg === "string") throw new Refused(status, core.refusal(status, obj.msg));
  throw new Silent();                                      // Serve answers for a gate that does not
}

async function loadList() {
  let bytes;
  try {
    const r = await fetch("/list.json", { credentials: "omit", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(CALL_MS) });
    if (!r.ok) throw new Error();
    bytes = await r.arrayBuffer();
  } catch { throw new Silent(); }
  const doc = JSON.parse(new TextDecoder().decode(bytes));
  list = { sha: core.hex(await core.sha256(bytes)), actions: new Map(doc.actions.map((a) => [a.id, a])) };
}

/** begin, the fingerprint, finish. Returns the run. Everything is checked in core.toSign before the phone asks. */
async function approve(action, params) {
  const answer = await call("begin", Object.keys(params).length ? { action, params } : { action });
  const publicKey = await core.toSign(answer, { action, params, listSha: list.sha, origin: ORIGIN, host: HOST }, now(), memory);
  checkAddress();
  const run = await core.runId(answer.nonce);               // the page's own name for it: no answer can put another in its place
  tries.keep({ nonce: answer.nonce, run, action, t: now() });        // before anything can run: only its nonce can check in
  let c;
  try { c = await navigator.credentials.get({ publicKey }); } catch (e) {
    throw new Stop(e.name === "NotAllowedError" ? "There was no fingerprint, or it took too long. Nothing ran."
      : "The phone could not sign (" + e.name + "). Nothing ran.");
  }
  checkAddress();
  const r = c.response, body = { nonce: answer.nonce, credentialId: core.b64u(c.rawId), clientDataJSON: core.b64u(r.clientDataJSON),
    authenticatorData: core.b64u(r.authenticatorData), signature: core.b64u(r.signature),
    userHandle: r.userHandle && r.userHandle.byteLength ? core.b64u(r.userHandle) : null };
  tries.signed(run, await core.keyRef(body.credentialId));
  handed++;
  let maybe = false;       // it may have arrived although no good answer came back; Chrome resends by itself, so also at the first "busy"
  try {
    for (let i = 0; ; i++) {
      try { await call("finish", body); return run; } catch (e) {       // the same try again: the gate knows it
        maybe ||= !(e instanceof Refused) || e.status === 429 || e.status >= 500;
        if (!maybe) throw e;
        if (i >= 4) return run;                                        // watch for its result
        say("The server does not answer. Trying again…");
        await sleep(1000);
      }
    }
  } finally { handed--; }
}

/** The state of one run. An answer about another run counts as none. */
async function stateOf(run, nonce = null) {
  const res = nonce ? await call("reach", { nonce }) : await call("result", { run });
  if (!res || res.run !== run) throw new Silent();
  return res;
}

/** Show what went wrong, in the words of whoever knows, and a way on. */
function failed(e, retry) {
  if (e instanceof Silent) return silent(retry);
  const known = e instanceof Stop || e instanceof Refused;
  show(stateHead("bad", "cross", e instanceof Refused ? "Refused" : "Stopped"),
    h("p", {}, known ? e.message : "Something in this page went wrong (" + e.name + "). Look at the last runs before you try again."),
    retry && button("Try again", retry, "main"), homeButton());
}

function silent(retry) {
  const me = show(stateHead("wait", "warn", "The server does not answer"), list && notBackLines([...broken]),
    h("p", {}, "This page keeps trying by itself. Is Tailscale on, on this phone?"),
    h("p", { class: "quiet" }, "If a change just cut the phone off, wait: without a sign from this phone it is put back by itself after 10 minutes."),
    button("Try now", retry, "main"));
  setTimeout(() => { if (view === me && !dead) retry(); }, 5000);
}

// --- the first screen ------------------------------------------------------------------------------------------------

async function open() {
  const from = view;
  try {
    if (!list) await loadList();
    let waiting = null, refused = null, window_ = null;    // first the check-in: a registration may not keep it waiting
    try { waiting = await call("result", {}); } catch (e) { if (e instanceof Silent) throw e; refused = e; }
    if (view !== from) return;                             // another screen came first: this answer is late
    if (waiting && waiting.run && !away.has(waiting.run) && tries.nonceOf(waiting.run)) return follow(waiting.run, waiting);
    // every try that was handed over and has no end yet gets its watcher now, so none can hide the check-in of another
    const watched = tries.pending(now()).map((t) => watch(t.run));
    await Promise.all(watched.map((w) => w.asked));
    if (view !== from) return;
    const at = (states) => watched.find((w) => w.on && !away.has(w.run) && states.includes(w.res && w.res.state));
    const first = at(["waiting"]) || at(["running"]) || watched.find((w) => w.on && !away.has(w.run) && !passed.has(w.run));
    if (first) return follow(first.run, first.res);
    try { window_ = await call("enrol", {}); } catch (e) { if (e instanceof Silent) throw e; }
    if (view !== from) return;
    if (window_) return five.sentFor(window_.sitting) && five.get(now()) ? compare(five.get(now())) : setup(window_);
    const words = five.get(now());                         // a registration the PC may still be asking about; 403: no owner yet
    if (words && (refused ? refused.status === 403 : !WANTED && !(waiting.run && !away.has(waiting.run)))) return compare(words);
    if (refused) throw refused;
    if (waiting.run && !away.has(waiting.run)) return follow(waiting.run, waiting);
    if (WANTED && !opened) {
      opened = true;
      if (list.actions.has(WANTED)) return ask(list.actions.get(WANTED));
      return failed(new Stop("The link names something that is not on the list. Nothing ran."));
    }
    return await home();
  } catch (e) { if (view === from) failed(e, open); }
}
let opened = false;

const OUTCOMES = { done: ["ok", "check", "Done"], undone: ["wait", "back", "Put back"], stopped: ["wait", "stop", "Stopped before it changed anything"],
  failed: ["bad", "cross", "Failed"], refused: ["bad", "stop", "Refused"], "key-checked": ["ok", "key", "Key works"] };
const REASONS = { paused: "root changes are paused", "rate-limit": "too often", game: "a game was running", busy: "something else was running",
  expired: "too late", "used-nonce": "sent twice", "list-changed": "the list had changed", signature: "a wrong signature",
  "revoked-key": "the key was ended", "unknown-key": "an unknown key", "wrong-device": "another device",
  "older-than-last": "a newer one came first", "script-changed": "its script had changed", "root-files": "root's files are not in order" };
const passed = new Set();                                 // tries without a result that the owner walked away from
const away = new Set();                                   // runs under way that the owner walked away from: named on the list, not shown first
const broken = new Set();                                 // actions whose undo failed, as this page saw it, until the history was read
let homeView = -1;

// --- the watcher of a run: one for each, whatever is on screen ---------------------------------------------------------

const watchers = new Map();

/** Asks for the state of a run until it has an end, and checks in while it waits. A screen that shows the run reads it here and
 * never asks by itself. asked: the first answer came, or did not. on: it still asks. unknown: Zeus knows no such try. */
function watch(run, first = null) {
  if (watchers.has(run)) return watchers.get(run);
  const nonce = tries.nonceOf(run), t = tries.pending(now()).find((x) => x.run === run);
  const w = { run, res: first, on: true, unknown: false, quiet: null, heard: performance.now(), shown: 0 };
  watchers.set(run, w);
  const end = () => { w.on = false; tries.over(run); watchers.delete(run); away.delete(run); };
  const ask = async () => {
    const before = w.res && w.res.state;
    try {
      w.res = await stateOf(run, before === "waiting" ? nonce : null);
      w.heard = performance.now();
      w.quiet = null;
      if (ENDS[w.res.state]) {
        end();
        if (w.res.state === "failed" && w.res.undo_ok === false) broken.add(tries.actionOf(run) || w.res.action);
      } else if (!w.res.state && t && now() - t.t > 900 && !w.shown) end();      // root answers a try within minutes, or never
    } catch (e) {
      w.quiet = e instanceof Refused ? e : new Silent();          // busy, or cut off: one missing answer is no end
      if (e instanceof Refused && e.status === 404) { w.unknown = true; end(); }
    }
    if (view === homeView && !dead && (w.res && w.res.state) !== before) home();       // the list says what is under way, and what failed
  };
  w.asked = first ? Promise.resolve() : ask();
  (async () => {
    await w.asked;
    while (w.on) {
      const slow = () => !w.shown && !(w.res && w.res.state);          // no answer yet, and nobody looks: every 5 s
      await sleep(w.shown || slow() ? POLL_MS : 2 * POLL_MS);
      for (let i = 1; i < 5 && slow(); i++) await sleep(POLL_MS);
      if (w.on) await ask();
    }
  })();
  return w;
}
const underWay = (w) => w.on && w.res && ["running", "waiting"].includes(w.res.state);

/** The list. A run that waits for this phone's check-in comes before it, also when it starts to wait only later. */
async function home() {
  const from = view;
  let lines = null, unsolved = null, quiet = false, waiting = null;
  try {
    waiting = await waitingRun();
    if (view !== from) return;
    if (waiting) return follow(waiting.run, waiting);      // before anything else is asked: a check-in waits for nothing
    ({ lines, unsolved } = await call("history", {}));
    broken.clear();                                        // the gate read the whole log
  } catch (e) { if (view !== from) return; if (e instanceof Silent) return silent(home); quiet = true; }
  if (view !== from) return;                               // another screen came first: this answer is late
  const still = [...watchers.values()].filter(underWay);
  const of = (kind) => [...list.actions.values()].filter((a) => a.kind === kind);
  const item = (a) => h("li", {}, button(a.title, () => ask(a), "", a.icon));
  const history = Array.isArray(lines) ? lines.filter((x, _, all) => !(ofUndo(x) && all.some((y) => PUT_BACK[y.reach] && y.run === "r" + x.run.slice(1)))) : [];
  const notBack = [...new Set([...(Array.isArray(unsolved) ? unsolved : []), ...broken])], bad = notBack.length > 0;
  homeView = show("Zeus", still.map((w) => [h("p", {}, w.res.state === "waiting" && !tries.nonceOf(w.run)
    ? titleOf(w.res.action) + ": this will be undone soon. To keep it, open Zeus in the browser you started it from."
    : w.res.state === "waiting" ? "This waits for your phone's check-in, and this page goes on with it: " + titleOf(w.res.action) + "."
    : "This may still be running: " + (titleOf(tries.actionOf(w.run)) || "a change") + "."), button("Look at it", () => { away.delete(w.run); follow(w.run, w.res); }, "", "clock")]),
    notBackLines(notBack),
    h("p", { class: "quiet" }, (bad || quiet || away.size || still.length ? "" : "Nothing is waiting for you. ") + "Choose something below; you confirm it with your fingerprint."),
    h("h2", {}, "Change something"), h("ul", {}, [...of("change"), ...of("put-back")].map(item)),
    h("h2", {}, "Check"), h("ul", {}, of("check").map(item), h("li", {}, button("Check the keys of this phone", checkKeys, "", "key"))),
    h("h2", {}, "Last runs"),
    quiet ? h("p", {}, "The last runs could not be read.") : history.length ? h("ul", {}, history.slice().reverse().map(runLine))
      : h("p", { class: "quiet" }, "Nothing ran yet."));
}

const notBackLines = (ids) => ids.map((id) => h("p", { class: "state small bad" }, icon("cross"), h("span", { class: "word" }, (titleOf(id) || "A change") + ": could not be put back. Look at it at the PC.")));

async function waitingRun() {
  let res;
  try { res = await call("result", {}); } catch (e) { if (e instanceof Silent) throw e; return null; }
  return res.run && !away.has(res.run) ? res : null;
}

const PUT_BACK = { undone: OUTCOMES.undone, "undo-failed": ["bad", "cross", "Could not be put back"] };
/** Root writes the undo of a put-back on a line of its own, with u for r in its run's name. The change's line says it already. */
const ofUndo = (x) => typeof x.run === "string" && x.run[0] === "u";

function runLine(x) {
  const [kind, ic, word] = ofUndo(x) ? (x.outcome === "undone" ? ["wait", "back", "A put-back ran"] : ["bad", "cross", "A put-back failed"])
    : x.undo === "failed" ? PUT_BACK["undo-failed"] : PUT_BACK[x.reach] || OUTCOMES[x.outcome] || ["wait", "warn", "Unreadable line"];
  const why = x.outcome === "refused" && x.reason ? ": " + (REASONS[x.reason] || "see the log at the PC") : "";
  return h("li", { class: "run " + kind }, icon(ic), h("span", {}, h("span", { class: "word" }, word), why),
    h("span", { class: "quiet" }, [x.outcome === "key-checked" ? "A check of one key" : titleOf(x.action) || "An action that is not on the list", x.t && day(x.t)].filter(Boolean).join(" · ")));
}

// --- asking ----------------------------------------------------------------------------------------------------------

let guard = new core.Guard();                             // of the action on screen
window.addEventListener("blur", () => guard.look(false, performance.now()));
document.addEventListener("visibilitychange", () => guard.look(false, performance.now()));

function ask(a) {
  const undo = a.undo && list.actions.get(a.undo);
  guard = new core.Guard();
  const words = [h("dl", { class: "card change" }, a.changes.map(([what, before, after]) => [h("dt", {}, what),
    h("dd", {}, before ? [before + " → ", h("b", {}, after)] : after)])),
  a.kind === "check" ? null : h("p", {}, undo ? "To undo it: “" + undo.title + "”, on this page." : "This changes no setting, so there is nothing to undo."),
  a.can_cut_you_off ? h("p", {}, "If your phone cannot reach the server afterwards, it is put back by itself after 10 minutes.") : null,
  a.game_check ? h("p", {}, "It does not start while a game runs.") : null].filter(Boolean);
  const go = h("button", { type: "button", class: "main", "aria-disabled": "true", "aria-describedby": "note" }, icon(a.icon), a.button);
  const note = h("p", { id: "note", class: "quiet note" }, "Read it first.");
  const me = show(a.title, ...words, go, note, homeButton());
  const seen = new Map(words.map((w) => [w, [false, false]]));       // the top and the bottom of every part
  const look = () => {
    if (view !== me) return;
    const here = document.visibilityState === "visible" && document.hasFocus();
    if (here) {
      for (const [w, s] of seen) {
        const r = w.getBoundingClientRect(), end_ = document.documentElement.clientHeight;
        s[0] ||= r.top >= 0 && r.top < end_;
        s[1] ||= r.bottom > 0 && r.bottom <= end_ + 1;
      }
    }
    const all = [...seen.values()].every(([t, b]) => t && b);
    guard.look(here && all, performance.now());
    const ready = guard.ready(performance.now());
    if (go.getAttribute("aria-disabled") !== String(!ready)) {
      go.setAttribute("aria-disabled", String(!ready));
      note.textContent = ready ? "Your phone asks for the fingerprint next." : "One moment.";
    } else if (!ready) note.textContent = all ? "One moment." : "Scroll down to read all of it first.";
    setTimeout(look, 100);
  };
  const press = (e) => { if (e.type !== "keydown" || (!e.repeat && (e.key === "Enter" || e.key === " "))) guard.press(performance.now()); };
  go.addEventListener("pointerdown", press);
  go.addEventListener("keydown", press);
  go.addEventListener("click", (e) => {
    if (!e.isTrusted || view !== me || !guard.click(performance.now())) return;
    start(a);
  });
  look();
}

async function start(a) {
  show(stateHead("wait", "key", "Your fingerprint, please"), h("p", {}, a.title), h("p", { class: "quiet" }, "Nothing runs before that."));
  try { await follow(await approve(a.id, {}), null); } catch (e) { failed(e, () => ask(a)); }
}

// --- following a run -------------------------------------------------------------------------------------------------

const ENDS = { done: ["ok", "check", "Done"], stopped: ["wait", "stop", "Stopped"], failed: ["bad", "cross", "Failed"],
  undone: ["wait", "back", "Put back"], superseded: ["wait", "clock", "Followed by a newer change"], refused: ["bad", "stop", "Refused"] };

const titleOf = (action) => (list.actions.get(action) || { title: "" }).title;

async function follow(run, first) {
  const w = watch(run, first), nonce = tries.nonceOf(run), mine = tries.actionOf(run);
  const actionOf = (res) => list.actions.get(mine || (res && res.action));
  const head = stateHead("wait", "clock", "Working…"), steps = h("ol", {});
  const what = h("p", {}, titleOf(mine)), text = h("p", { class: "note" }, "Sent to the server.");
  const me = show(head, what, text, steps);
  const on = () => view === me && !dead;
  const began = performance.now();
  let lock = null;
  handed++;
  w.shown++;
  const set = (word, sentence) => {
    head.querySelector(".word").textContent = word;
    text.textContent = sentence;
    say(word + " " + sentence);
  };
  const walk = () => {                                     // the watcher goes on. One nobody answers for hides nothing
    if (underWay(w)) { away.add(run); home(); } else { passed.add(run); open(); }
  };
  const leave = () => { if (!main.querySelector("button")) main.append(homeButton(walk)); };
  const awake = async () => {                              // the phone drops it whenever the page is hidden
    if (document.visibilityState !== "visible" || (lock && !lock.released)) return;
    try { lock = await navigator.wakeLock.request("screen"); } catch { /* the screen may go dark: nothing else changes */ }
  };
  const tell = () => {
    const res = w.res, a = actionOf(res), state = res && res.state, long = performance.now() - began > 40000;
    const back = res && res.deadline ? "at " + time(res.deadline) : "after 10 minutes";
    if (a) what.textContent = a.title;
    if (w.quiet) {
      if (performance.now() - w.heard < SILENT_MS) return;
      const why = w.quiet instanceof Refused ? w.quiet.message + " " : "";
      if (long) leave();
      set(why ? "No answer yet" : "The server does not answer", why + "This page keeps trying." + (state === "waiting" || (a && a.can_cut_you_off)
        ? " If the change cut your phone off, it is put back by itself " + back + "." : " What was started goes on without it."));
      return;
    }
    if (res) steps.replaceChildren(...stepLines(res));
    if (state === "waiting") {
      set("Your phone still has to check in", nonce ? "One moment: this page does it by itself."
        : "This change will be undone " + back + (res.deadline ? " or a little later" : "") + ". To keep it, open Zeus in the browser you started it from.");
      if (!nonce || long) leave();
    } else if (long) {                                     // also when it is said to run: root may have died in the middle
      set("No result from the server yet", "It may still run. Wait a minute, then look at the last runs before you try again.");
      leave();
    } else set("Working…", state === "running" ? "The server is doing it now." : "Sent to the server.");
  };
  try {
    while (on()) {
      if (w.res && ENDS[w.res.state]) return finished(w.res, actionOf(w.res));
      if (w.unknown) throw new Stop("Zeus does not know this try. Look at the last runs before you try again.");
      if (!w.on) return walk();
      const other = !(w.res && w.res.state) && [...watchers.values()].find((x) => x !== w && underWay(x) && !away.has(x.run));
      if (other) return follow(other.run, other.res);      // one that runs or waits comes before one without an answer
      tell();
      await awake();
      await sleep(250);
    }
  } catch (e) { if (on()) failed(e); } finally { handed--; w.shown--; if (lock) lock.release().catch(() => {}); }
}

/** What the owner can do about it, when root's sentence does not say it. */
function nextStep(res, a) {
  if (res.state !== "failed") return null;
  if (res.undo_ok) return "The setting is as it was before.";
  return a && a.undo ? "Look at it at the PC before you try anything else." : "Try it once more. If it fails again, look at it at the PC.";
}

const stepLines = (res) => core.progress(res.steps).map(([n, of]) => h("li", { class: "quiet" }, "Step " + n + " of " + of));

function finished(res, a) {
  const said = core.sentence(res.sentence, a && a.title) || (["done", "undone"].includes(res.state) ? "" : "The log at the PC says why.");
  tries.over(res.run);
  if (res.state === "done") five.proven(tries.keyOf(res.run));
  const [kind, ic, word] = ENDS[res.state], undo = a && a.undo && list.actions.get(a.undo);
  show(stateHead(kind, ic, word), a && !said.includes(a.title) && h("p", {}, a.title), said && h("p", {}, said), nextStep(res, a) && h("p", {}, nextStep(res, a)),
    res.state === "done" && a && a.can_cut_you_off && h("p", { class: "quiet" }, "The server still answers this phone."),
    stepLines(res).length ? h("ol", {}, stepLines(res)) : null,
    res.state === "done" && undo ? button(undo.button, () => ask(undo), "", undo.icon) : null, homeButton());
  say(word + ". " + said);
}

// --- the check of every key ------------------------------------------------------------------------------------------

function checkKeys() {
  const keys = myKeys.all().filter((k) => list.actions.has(k.action));
  const rows = keys.map((k) => {
    const status = h("p", { class: "quiet" }, "Not checked yet"), a = list.actions.get(k.action);
    const b = button(a.title, async () => {
      if (b.getAttribute("aria-disabled") === "true") return;
      b.setAttribute("aria-disabled", "true");
      status.textContent = "Your fingerprint, please";
      try {
        const run = await approve("check-key", { key: k.ref });
        let res = { state: null };
        for (let i = 0; i < 40 && !ENDS[res.state]; i++) {
          await sleep(i ? POLL_MS : 300);
          try { res = await stateOf(run); } catch (e) { if (!(e instanceof Silent)) throw e; }
        }
        const works = res.state === "done";
        if (ENDS[res.state]) tries.over(run);
        if (works) five.proven(tries.keyOf(run));
        status.className = "state small " + (works ? "ok" : "bad");
        status.replaceChildren(icon(works ? "check" : "cross"), h("span", { class: "word" }, works ? "Works" : core.sentence(res.sentence, a.title) || "This key did not check out. Look at the PC."));
      } catch (e) { status.textContent = e instanceof Silent ? "The server does not answer." : e.message; }
      b.setAttribute("aria-disabled", "false");
      say(a.title + ": " + status.textContent);
    }, "", "key");
    return h("li", { class: "keyrow" }, b, status);
  });
  show("The keys of this phone", h("p", {}, "There is one key for each action. A check asks for your fingerprint and runs nothing."),
    h("p", { class: "quiet" }, "Each check is one of the 10 tries this phone has in 10 minutes."),
    rows.length ? h("ul", {}, rows) : h("p", {}, "This browser does not know its keys (its data was cleared, perhaps)."),
    five.get(now()) && button("Show the five words again", () => compare(five.get(now()) || []), "", "back"),
    rows.length ? null : h("p", { class: "quiet" }, "Looking for them takes " + list.actions.size + " tries."),
    rows.length ? null : button("Look for them", findKeys, "main"), homeButton());
}

async function findKeys() {
  const found = [], from = view;
  say("Looking…");
  try {
    for (const a of list.actions.values()) {
      if (view !== from) return;
      try {
        for (const c of (await call("begin", { action: a.id })).allowCredentials) found.push({ ref: await core.keyRef(c.id), action: a.id });
      } catch (e) { if (!(e instanceof Refused) || e.status !== 404) throw e; }        // 404: no key for this one
    }
    if (view !== from) return;
    if (!found.length) return failed(new Stop("Zeus knows no key of this phone. Register it at the PC: sudo zeus-root enroll"));
    myKeys.set(found);
    checkKeys();
  } catch (e) { if (view === from) failed(e, findKeys); }
}

// --- the first registration ------------------------------------------------------------------------------------------

function setup(w) {
  const wanted = w.actions.map((x) => ({ ...x, a: list.actions.get(x.action) }));
  if (!wanted.length || wanted.some((x) => !x.a) || w.rpId !== HOST) return failed(new Stop("The registration does not fit this page's list. Close it at the PC and start again."));
  const code = h("input", { class: "code", inputmode: "numeric", autocomplete: "off", maxlength: "7", "aria-describedby": "note" });
  const name = h("input", { autocomplete: "off", maxlength: "40", value: "My phone" });
  const note = h("p", { id: "note", class: "quiet note" }, "The PC shows the code. You did not start this at the PC? Then close this page.");
  const go = button("Make " + wanted.length + " keys", next, "main", "key");
  const made = [];
  let busy = false, maybe = false;                         // maybe: a try may have reached the PC although no answer came back
  show("Set up this phone", h("p", {}, "Look at the address above: it must be"), h("p", { class: "card" }, h("b", {}, ORIGIN.replace("https://", ""))),
    h("label", {}, "Pairing code", code), h("label", {}, "A name for this phone", name),
    h("p", {}, "Then touch the sensor " + (wanted.length === 1 ? "once" : wanted.length + " times: once for each action") + "."), go, note);
  const tell = (text) => { note.textContent = text; say(text); };

  async function next() {
    if (busy) return;
    if (!/^[0-9]{6}$/.test(code.value.replace(/\s/g, ""))) { tell("The code has 6 digits."); code.focus(); return; }
    if (!name.value.trim()) { tell("Give the phone a name."); name.focus(); return; }
    busy = true;
    go.setAttribute("aria-disabled", "true");
    try {
      while (made.length < wanted.length) {
        const x = wanted[made.length];
        tell("Key " + (made.length + 1) + " of " + wanted.length + ": " + x.a.title);
        checkAddress();
        made.push(await create(w, x));
      }
      // the words first, and kept: the PC may ask for them although its answer never comes back here
      const check = await core.checkWords(w.sitting, made.map((k, i) => ({ ...k, userId: wanted[i].userId })), await loadWords());
      const refs = await Promise.all(made.map((k) => core.keyRef(k.credentialId)));
      five.keep(check, refs, now(), w.sitting);
      const go_on = (unsure) => { myKeys.set(made.map((k, i) => ({ ref: refs[i], action: k.action })));
        return compare(check, () => { again("Type the code again. The keys are made already."); }, unsure); };
      try {
        await call("enrol", { sitting: w.sitting, code: code.value.replace(/\s/g, ""), label: name.value.trim(), keys: made });
      } catch (e) {
        maybe ||= e instanceof Silent || e.status >= 500;               // and once so, a later refusal takes nothing back
        if (maybe && (e instanceof Silent || e.status >= 500 || e.status === 409)) return go_on(true);
        if (!maybe) five.drop();
        throw e;
      }
      maybe = true;
      return go_on(false);
    } catch (e) {
      if (dead) return;
      if (e instanceof Refused && (e.status === 409 || e.status === 429)) {            // this registration is over: a new one needs a new page
        show(stateHead("bad", "stop", "Stopped"), h("p", {}, e.message), button("Open it again", () => location.reload(), "main"));
        return;
      }
      again(e instanceof Silent ? "The server does not answer. Press the button again."
        : e instanceof Stop || e instanceof Refused ? e.message : "The phone could not make the key (" + e.name + "). Press the button again.");
    }
  }
  function again(text) {
    if (!go.isConnected) { show("Set up this phone", h("label", {}, "Pairing code", code), h("label", {}, "A name for this phone", name), go, note); }
    busy = false;
    go.setAttribute("aria-disabled", "false");
    go.lastChild.textContent = made.length ? "Go on" : "Make " + wanted.length + " keys";
    tell(text);
  }
}

async function create(w, x) {
  let c;
  try {
    c = await navigator.credentials.create({ publicKey: { rp: { id: HOST, name: "Zeus" }, challenge: core.unb64u(w.sitting),
      user: { id: core.unb64u(x.userId), name: x.a.sheet, displayName: x.a.sheet },
      pubKeyCredParams: w.algs.map((alg) => ({ type: "public-key", alg })), timeout: 120000, attestation: "none",
      authenticatorSelection: { authenticatorAttachment: "platform", residentKey: "required", userVerification: "required" } } });
  } catch (e) {
    throw new Stop(e.name === "NotAllowedError" ? "There was no fingerprint, or it took too long. Press the button to go on."
      : "The phone could not make the key (" + e.name + ").");
  }
  const r = c.response;
  return { action: x.action, credentialId: core.b64u(c.rawId), publicKey: core.b64u(r.getPublicKey()), alg: r.getPublicKeyAlgorithm(),
    clientDataJSON: core.b64u(r.clientDataJSON), authenticatorData: core.b64u(r.getAuthenticatorData()) };
}

async function loadWords() {
  try {
    const r = await fetch("/words.txt", { credentials: "omit", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(CALL_MS) });
    if (!r.ok) throw new Error();
    return (await r.text()).trim().split("\n");
  } catch { throw new Silent(); }
}

/** The owner's last steps. wrongCode: how to go back to the code, while this page still has the keys. */
function compare(words, wrongCode = null, unsure = false) {
  const again = h("p", {}, "At the PC, press Ctrl and C together. Then run ", h("b", {}, "sudo zeus-root enroll"), " again.");
  show("Finish at the PC", !wrongCode && h("p", {}, "Does the PC ask you nothing? Then it did not get the keys: start again there, as under “Something wrong?”."),
    unsure && h("p", {}, "The server did not answer, but the PC may have the keys. Does it ask you something? Then go on here. If not, open “Something wrong?” and type the code again."),
    h("ol", { class: "todo" },
    h("li", {}, h("p", {}, "The PC shows a device and a login. Are they yours? Then type ", h("b", {}, "yes"), " there.")),
    h("li", {}, h("p", {}, "Type these five words there, all on one line. Then press Enter:"),
      h("p", { class: "card words" }, words.map((w) => [h("span", {}, w), " "]))),
    h("li", {}, h("p", {}, "Wait until the PC says “Registered”. Then press this:"), button("Check the keys", checkKeys, "main", "key"))),
  h("details", {}, h("summary", {}, "Something wrong?"),
    h("h2", {}, "The PC says that the code is wrong"),
    wrongCode ? [h("p", {}, "You mistyped the 6 digits. Your fingerprints are kept."), button("Type the code again", wrongCode)]
      : h("p", {}, "Start again at the PC, as below."),
    h("h2", {}, "The PC says that the words did not match"), h("p", {}, "After a typing slip, type them again: you have three tries. "
      + "If you typed exactly these words, the server did not get the keys this phone made. Then stop until you know why."),
    h("h2", {}, "You want to start again"), again),
  wrongCode ? null : homeButton());
}

// --- the rules of the page itself ------------------------------------------------------------------------------------

function checkAddress() {
  if (location.href !== START) {
    end("The address changed", "The address of this page changed while it was open, so it stopped. It starts nothing more.");
    throw new Stop("The address of this page changed.");
  }
}
for (const ev of ["hashchange", "popstate"]) window.addEventListener(ev, () => { if (!handed && ![...watchers.values()].some(underWay)) try { checkAddress(); } catch { /* it ended */ } });
window.addEventListener("pageshow", (e) => { if (e.persisted) location.reload(); });

if (window.top !== window) end("Stopped", "This page does not work inside another page.", false);
else if (window.opener !== null) end("Stopped", "Another page opened this one and could still reach it. Close it and open Zeus from your home screen, or type its address.", false);
else if (!window.PublicKeyCredential || !crypto.subtle) end("Stopped", "This browser cannot use passkeys. Open the page in Chrome.", false);
else open();
