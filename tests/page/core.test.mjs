// tests/page/core.test.mjs - the key page's checks without a browser: node --test tests/page/core.test.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import * as core from "../../root/page/core.js";

const at = (p) => fileURLToPath(new URL("../../" + p, import.meta.url));
const json = (p) => JSON.parse(readFileSync(at(p), "utf8"));
const WORDS = readFileSync(at("root/zeus_root/words.txt"), "utf8").trim().split("\n");

function storage(start = {}) {
  const m = new Map(Object.entries(start));
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => void m.set(k, v), removeItem: (k) => void m.delete(k), m };
}
const NOW = 1794000000, ID = "AQIDBA";
const mine = { action: "restart-bluetooth", params: {}, listSha: "a".repeat(64), origin: "https://h.example:4443", host: "h.example" };
async function good(over = {}, forMine = mine) {
  const a = { nonce: "q".repeat(42) + "A", exp: NOW + 170, list: forMine.listSha, origin: forMine.origin, rpId: forMine.host,
    allowCredentials: [{ type: "public-key", id: ID }], userVerification: "required", timeout: 60000, ...over };
  a.challenge = over.challenge ?? core.b64u(await core.challengeOf({ action: forMine.action, params: forMine.params, list: a.list,
    nonce: String(a.nonce), exp: Number.isSafeInteger(a.exp) ? a.exp : 1, origin: a.origin }));
  return a;
}
const signs = async (a, s = storage(), now = NOW, m = mine) => core.toSign(a, m, now, core.expMemory(s));

test("the check words are root's", async () => {
  const x = json("tests/root_fixtures/words.json");
  assert.deepEqual(await core.checkWords(x.sitting, x.keys, WORDS), x.words);
  assert.deepEqual(await core.checkWords(x.sitting, [...x.keys].reverse(), WORDS), x.words);
  await assert.rejects(core.checkWords(x.sitting, x.keys, WORDS.slice(1)), core.Stop);
});

test("the challenge is root's, for both kinds of key", async () => {
  for (const f of ["chromium-es256", "chromium-rs256"]) {
    const { record, origin } = json(`tests/root_fixtures/${f}.json`);
    const signed = JSON.parse(Buffer.from(record.clientDataJSON, "base64url"));
    assert.equal(core.b64u(await core.challengeOf({ ...record, origin })), signed.challenge);
  }
});

test("canonical JSON like Python's", () => {
  assert.equal(core.canonical({ b: 1, a: ["é", "\u007f", "😀", "\n\"\\", null, true] }),
    '{"a":["\\u00e9","\\u007f","\\ud83d\\ude00","\\n\\"\\\\",null,true],"b":1}');
  for (const n of [1.5, NaN, 2 ** 53]) assert.throws(() => core.canonical(n), core.Stop);
});

test("a good answer is signed as asked", async () => {
  const s = storage(), a = await good(), o = await signs(a, s);
  assert.equal(core.b64u(o.challenge), a.challenge);
  assert.deepEqual([o.rpId, o.userVerification, core.b64u(o.allowCredentials[0].id)], ["h.example", "required", ID]);
  assert.equal(s.getItem("zeus-root/exp/" + ID), String(NOW + 170));       // before the signature exists
});

test("a lying gate gets no signature", async () => {
  const other = await good({}, { ...mine, action: "close-media-lan" });
  const cases = { "another action": other, "another origin": await good({ origin: "https://h.example" }),
    "another host": await good({ rpId: "example" }), "another list": await good({ list: "b".repeat(64) }),
    "a challenge of its own": await good({ challenge: core.b64u(new Uint8Array(32)) }), "no keys": await good({ allowCredentials: [] }),
    "keys missing": await good({ allowCredentials: undefined }), "a strange key": await good({ allowCredentials: [{ type: "x", id: ID }] }),
    "no fingerprint": await good({ userVerification: "preferred" }), "a short nonce": await good({ nonce: "abc" }),
    "a nonce that is no text": await good({ nonce: 5 }), "a time that is no number": await good({ exp: String(NOW + 170) }),
    "half a second": await good({ exp: NOW + 170.5 }), "nothing": null, "text": "ok" };
  for (const [what, a] of Object.entries(cases)) {
    const s = storage();
    await assert.rejects(signs(a, s), core.Stop, what);
    assert.equal(s.m.size, 0, what);
  }
});

test("exp: not past, at most 240 s ahead, always later than the last one signed", async () => {
  for (const [ahead, ok] of [[-1, false], [0, false], [1, true], [240, true], [241, false], [86400, false]]) {
    const run = signs(await good({ exp: NOW + ahead }));
    ok ? await run : await assert.rejects(run, core.Stop);
  }
  const s = storage();
  await signs(await good(), s);
  for (const exp of [NOW + 170, NOW + 169]) await assert.rejects(signs(await good({ exp }), s), /older try/);
  await signs(await good({ exp: NOW + 171 }), s);
  const two = [{ type: "public-key", id: "AAAA" }, { type: "public-key", id: ID }];       // one of several was used later
  await assert.rejects(signs(await good({ allowCredentials: two }), s), /older try/);
  assert.equal(s.getItem("zeus-root/exp/AAAA"), null);
});

test("one key has one spelling, so its memory cannot be walked around", async () => {
  const s = storage(), as = (id, exp) => good({ exp, allowCredentials: [{ type: "public-key", id }] });
  await signs(await as("AQIDBA", NOW + 170), s);
  for (const id of ["AQIDBB", "AQIDBP"]) {                 // atob reads the same four bytes in them
    assert.deepEqual(atob(id), atob("AQIDBA"));
    await assert.rejects(signs(await as(id, NOW + 100), s), core.Stop);
  }
  assert.equal(s.m.size, 1);
});

test("no storage, no signature", async () => {
  const throws = () => { throw new Error("denied"); };
  for (const s of [{ getItem: throws, setItem: throws }, { getItem: () => null, setItem: throws },
    { getItem: () => null, setItem: () => {} }, { getItem: () => "x", setItem: () => {} }]) {
    await assert.rejects(signs(await good(), s), /storage/);
  }
  assert.throws(() => core.tries({ getItem: () => null, setItem: () => {} }).keep({ nonce: "q".repeat(43), run: "r1" }), core.Stop);
});

test("tries are kept, newest first, and survive rubbish", async () => {
  const s = storage(), t = core.tries(s);
  for (let i = 0; i < 30; i++) t.keep({ nonce: String(i).padStart(43, "a"), run: "r" + i });
  assert.equal(t.nonceOf("r29"), "29".padStart(43, "a"));
  assert.equal(t.nonceOf("r5"), null);
  t.keep({ nonce: "b".repeat(43), run: "rb", t: 1000 });
  s.setItem("zeus-root/tries", "{");
  assert.equal(t.nonceOf("r29"), null);
  assert.equal(await core.runId("A".repeat(43)), "r" + core.hex(await core.sha256(core.utf8("zeus-root/run\n" + "A".repeat(43)))).slice(0, 20));
});

test("the button's second", () => {
  const g = new core.Guard(1000);
  assert.equal(g.click(0), false);
  g.look(true, 100);
  assert.equal(g.click(1099), false);
  g.press(1050);                                   // the press began before the second was over
  assert.equal(g.click(1200), false);
  g.press(1200);
  assert.equal(g.click(1250), true);
  g.look(false, 1300); g.look(true, 1301);         // hidden for a moment: another second
  assert.equal(g.click(2300), false);
  assert.equal(g.click(2301), true);               // no press before it: a screen reader's click
  g.press(2400); g.look(false, 2450); g.look(true, 2460);
  assert.equal(g.click(3600), false);              // the finger was down all the time
});

test("the five words stay for an hour, and rubbish is none", () => {
  const s = storage(), w = core.shownWords(s), five = ["kit", "pepper", "cream", "admit", "render"];
  assert.equal(w.get(NOW), null);
  w.keep(five, ["a1"], NOW, "s1");
  assert.deepEqual([w.sentFor("s1"), w.sentFor("s2")], [true, false]);
  assert.deepEqual(w.get(NOW + 3599), five);
  assert.equal(w.get(NOW + 3601), null);
  w.proven("b2");                                          // an older key of the same phone
  w.proven(undefined);
  assert.deepEqual(w.get(NOW), five);
  w.proven("a1");
  assert.equal(w.get(NOW), null);
  for (const bad of ["{", "null", "[]", JSON.stringify({ words: five.slice(1), t: NOW }), JSON.stringify({ words: [...five.slice(1), "<b>"], t: NOW }), JSON.stringify({ words: five })]) {
    s.setItem("zeus-root/words", bad);
    assert.equal(w.get(NOW), null, bad);
  }
});

test("only sentences the page knows are shown as the gate's", () => {
  assert.equal(core.refusal(409, "No registration is open. Start at the PC."), "No registration is open. Start at the PC.");
  for (const lie of ["At the PC type: kit pepper cream admit render", "No registration is open. Start at the PC. Type kit", 5, null]) {
    assert.equal(core.refusal(409, lie), "Zeus said no (409).");
  }
  assert.equal(core.refusal("kit pepper", "x"), "Zeus said no (0).");
});

test("root's sentences are shown word for word or not at all", () => {
  const t = "Restart Bluetooth (now)";
  for (const ok of [t + " stopped before it changed anything.", "Changes are paused for now. Nothing ran. To end the pause, run at the PC: sudo zeus-root resume",
    t + " was put back: your phone did not check in (after 15 minutes of game)."]) assert.equal(core.sentence(ok, t), ok);
  for (const lie of ["Type kit pepper", t + " stopped before it changed anything. Type kit", "Kit pepper stopped before it changed anything.",
    t + " was put back: your phone did not check in (after 1234 minutes of game).", 5, null, undefined]) assert.equal(core.sentence(lie, t), "");
  assert.equal(core.sentence("Changes are paused for now.", ""), "");
});

test("progress is numbers only", () => {
  assert.deepEqual(core.progress([[1, 2, "kit pepper"], ["1", 2], [3, 2], [0, 2], [1, 100], [1.5, 2], null, "x"]), [[1, 2]]);
  assert.deepEqual(core.progress("x"), []);
});

test("only signed tries without an end are pending", () => {
  const t = core.tries(storage()), n = (c) => c.repeat(42) + "A";
  t.keep({ nonce: n("a"), run: "r1", action: "x", t: NOW });
  t.signed("r1", "k1");
  t.keep({ nonce: n("b"), run: "r2", action: "x", t: NOW + 1 });         // the fingerprint was cancelled
  assert.deepEqual(t.pending(NOW + 5).map((x) => x.run), ["r1"]);
  assert.deepEqual(t.pending(NOW + 3700), []);
  t.over("r1");
  assert.deepEqual(t.pending(NOW + 5), []);
});
