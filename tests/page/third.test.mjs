// Key-page recovery. No server, credentials or external traffic. Every request is intercepted.
// The third outside review. Run by tests/page/run.sh.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { runId } from "../../root/page/core.js";

const repo = fileURLToPath(new URL("../../", import.meta.url));
const { chromium } = createRequire(join(process.env.PLAYWRIGHT_FROM || repo, "package.json"))("playwright");
const origin = "https://h.example:4443";
const files = new Map(["index.html", "core.js", "page.js", "page.css", "icon.svg"].map(
  (file) => ["/" + file, join(repo, "root/page", file)]));
files.set("/", files.get("/index.html"));
files.set("/list.json", join(repo, "tests/root_fixtures/actions.json"));
files.set("/words.txt", join(repo, "root/zeus_root/words.txt"));

const nonce = "A".repeat(43), run = await runId(nonce), action = "close-media-lan";
const active = { run, action, nonce, ref: "1".repeat(16) };
const otherNonce = "B".repeat(42) + "A";
const cancelled = { nonce: otherNonce, run: await runId(otherNonce), action: "check-key" };
const setup = { sitting: nonce, rpId: "h.example", algs: [-7], actions: [{ action: "self-test", userId: otherNonce }] };
const waiting = { run, action, state: "waiting", steps: [] };
const idle = { run: null, state: null, steps: [] };
const refuse = (status, msg) => ({ status, json: { msg } });
const closed = refuse(409, "No registration is open. Start at the PC.");
const unknown = refuse(404, "This device started no such run.");
const busy = refuse(503, "Zeus is busy; try again in a moment.");

let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

async function phone(t, routes, tries = [], setupAge = null) {
  const page = await browser.newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(6000);
  const calls = [];
  await page.addInitScript(({ tries, setupAge }) => {
    const now = Date.now() / 1000;
    if (setupAge !== null) localStorage.setItem("zeus-root/setup", String(now - setupAge));
    if (tries.length) localStorage.setItem("zeus-root/tries",
      JSON.stringify(tries.map((x, i) => ({ ...x, t: now - i - 1 }))));
  }, { tries, setupAge });
  await page.route("**/*", (route) => {
    const request = route.request(), url = new URL(request.url());
    if (url.origin !== origin) return route.abort();
    if (files.has(url.pathname)) return route.fulfill({ path: files.get(url.pathname) });
    if (!url.pathname.startsWith("/api/")) return route.abort();
    const name = url.pathname.slice(5), body = request.postDataJSON();
    calls.push({ name, body });
    const handlers = { result: () => ({ json: idle }), enrol: () => closed,
      history: () => ({ json: { lines: [], unsolved: [] } }), ...routes };
    const answer = handlers[name]?.(body);
    return answer ? route.fulfill(answer) : route.abort();
  });
  await page.goto(origin + "/");
  await page.getByText("Opening…").waitFor({ state: "detached" });       // index.html itself says "Zeus" over "Opening…"
  return { page, calls };
}

async function leave(page) {
  await page.evaluate(() => {
    const before = performance.now.bind(performance);
    performance.now = () => before() + 45000;
  });
  await page.getByRole("button", { name: /Back to the list/ }).click();
}

test("a persistent per-run refusal must not route Back straight to the same run", async (t) => {
  const { page } = await phone(t, { result: (body) => body.run ? busy : { json: idle } }, [active]);
  await page.getByRole("heading", { name: /Working…|^Zeus$/ }).first().waitFor();
  if (await page.locator("h1").innerText() === "Working…") await leave(page);
  await page.getByRole("heading", { name: /Zeus|Working…/ }).first().waitFor();
  assert.equal(await page.locator("h1").innerText(), "Zeus");
});

test("returning to the same wait must not start two background check-ins", async (t) => {
  const { page, calls } = await phone(t, { result: () => ({ json: waiting }), reach: () => ({ json: waiting }) }, [active]);
  await page.getByRole("heading", { name: /still has to check in/ }).waitFor();
  // Hold only the background timers and fire one round together. No timing races.
  await page.evaluate(() => {
    const later = window.setTimeout;
    window.behind = [];
    window.setTimeout = (fn, delay, ...args) => delay === 2000 ? window.behind.push(fn) : later(fn, delay, ...args);
  });
  await leave(page);
  await page.getByRole("button", { name: "Look at it" }).click();
  await page.getByRole("heading", { name: /still has to check in/ }).waitFor();
  await leave(page);
  await page.getByRole("heading", { name: "Zeus", exact: true }).waitFor();
  await page.waitForTimeout(1100); // let cancelled foreground polls finish sleeping
  const count = () => calls.filter((x) => x.name === "reach").length;
  const before = count();
  const timers = await page.evaluate(() => { const q = window.behind.splice(0); q.forEach((fn) => fn()); return q.length; });
  await page.waitForFunction((n) => window.behind.length >= n, timers);
  assert.ok(count() - before <= 1, (count() - before) + " reach requests for the same run in one round");
});

test("a failed undo learned in the background must be shown on the open list", async (t) => {
  let failed = false;
  const { page } = await phone(t, {
    result: () => ({ json: failed ? idle : waiting }),
    history: () => ({ json: { lines: [], unsolved: failed ? [action] : [] } }),
    reach: () => ({ json: failed ? { run, action, state: "failed", undo_ok: false } : waiting }),
  }, [active]);
  await page.getByRole("heading", { name: /still has to check in/ }).waitFor();
  await leave(page);
  await page.getByRole("heading", { name: "Zeus", exact: true }).waitFor();
  failed = true;
  await page.waitForFunction(() => JSON.parse(localStorage.getItem("zeus-root/tries"))[0].over);
  await page.waitForTimeout(5300); // include the list's next refresh interval
  assert.match(await page.locator("main").innerText(), /could not be put back/i);
});

test("and it stays shown while the history cannot be read", async (t) => {
  let failed = false;
  const { page } = await phone(t, {
    result: () => ({ json: failed ? idle : waiting }),
    history: () => (failed ? null : { json: { lines: [], unsolved: [] } }),
    reach: () => ({ json: failed ? { run, action, state: "failed", undo_ok: false } : waiting }),
  }, [active]);
  await page.getByRole("heading", { name: /still has to check in/ }).waitFor();
  await leave(page);
  await page.getByRole("heading", { name: "Zeus", exact: true }).waitFor();
  failed = true;
  await page.getByRole("heading", { name: "The server does not answer" }).waitFor();
  assert.match(await page.locator("main").innerText(), /could not be put back/i);
});

test("a wait of another browser: the list does not promise a check-in", async (t) => {
  const { page, calls } = await phone(t, { result: () => ({ json: waiting }) });
  await page.getByRole("button", { name: /Back to the list/ }).click();
  await page.getByRole("heading", { name: "Zeus", exact: true }).waitFor();
  const text = await page.locator("main").innerText();
  assert.ok(!/goes on with it/.test(text), text);
  assert.match(text, /open Zeus in the browser you started it from/);
  assert.ok(!calls.some((c) => c.name === "reach"));
});

test("tries without an answer are asked for slowly", async (t) => {
  const many = [];
  for (let i = 0; i < 8; i++) { const n = String.fromCharCode(67 + i).repeat(42) + "A"; many.push({ nonce: n, run: await runId(n), action, ref: "2".repeat(16) }); }
  const { page, calls } = await phone(t, { result: (body) => ({ json: { ...idle, run: body.run || null } }) }, many);
  await page.getByRole("heading", { name: /Working/ }).waitFor();
  await page.waitForTimeout(500);
  const before = calls.length;
  await page.waitForTimeout(6000);
  assert.ok(calls.length - before < 24, (calls.length - before) + " calls in 6 s: more than 240 a minute are refused");
});

test("after a reload the words say what to do when the PC asks nothing", async (t) => {
  const { page } = await phone(t, {
    result: () => refuse(403, "This login may not use the key page."),
    enrol: (body) => (body.keys ? { json: { sent: true } } : { json: setup }),
  });
  await submit(page, 1);
  await page.reload();
  await page.locator(".words").waitFor();
  assert.match(await page.locator("main").innerText(), /Does the PC ask you nothing\?/);
});

async function submit(page, byte) {
  await page.getByLabel("Pairing code").fill("123456");
  await page.evaluate((byte) => {
    navigator.credentials.create = async () => ({ rawId: new Uint8Array(32).fill(byte), response: {
      clientDataJSON: new Uint8Array(9), getPublicKey: () => new Uint8Array(9).fill(byte),
      getPublicKeyAlgorithm: () => -7, getAuthenticatorData: () => new Uint8Array(9),
    } });
  }, byte);
  await page.getByRole("button", { name: /Make 1 key/ }).click();
  await page.locator(".words").waitFor();
  return page.locator(".words span").allTextContents();
}

test("409 on resubmission cannot erase words already needed at the PC", async (t) => {
  let sent = false;
  const { page } = await phone(t, {
    result: () => refuse(403, "This login may not use the key page."),
    enrol: (body) => {
      if (sent) return closed;
      if (!body.keys) return { json: setup };
      sent = true;
      return { json: { sent: true } };
    },
  });
  const first = await submit(page, 1);
  await page.locator("summary").click();
  await page.getByRole("button", { name: "Type the code again" }).click();
  await page.getByRole("button", { name: "Go on" }).click();
  await page.getByRole("heading", { name: /Stopped|Finish at the PC/ }).waitFor();
  await page.reload();
  await page.locator(".words, main h1:has-text('Refused'), button:has-text('Show the five words')").first().waitFor();
  const show = page.getByRole("button", { name: /Show the five words/ });
  if (await show.count()) await show.click();
  assert.deepEqual(await page.locator(".words span").allTextContents(), first);
});

test("a repeat submission while the PC is collecting the first must not silently replace its words", async (t) => {
  let count = 0, closedNow = false;
  const { page } = await phone(t, {
    result: () => refuse(403, "This login may not use the key page."),
    enrol: (body) => {
      if (closedNow) return closed;
      if (!body.keys) return { json: setup };
      count++;
      return { json: { sent: true } };
    },
  });
  const first = await submit(page, 1);
  await page.reload(); // the gate can still see the same window until the PC takes the first record
  await page.locator(".words, input.code").first().waitFor();
  if (await page.locator("input.code").count()) await submit(page, 2);
  closedNow = true; // the PC took the first submission
  await page.reload();
  await page.locator(".words, main h1:has-text('Refused'), button:has-text('Show the five words')").first().waitFor();
  const show = page.getByRole("button", { name: /Show the five words/ });
  if (await show.count()) await show.click();
  assert.deepEqual(await page.locator(".words span").allTextContents(), first, count + " batches sent in one sitting");
});

test("one signed try with no result cannot starve another run's check-in", async (t) => {
  const newer = { ...cancelled, ref: "2".repeat(16) };
  let becameWaiting = false;
  const { page, calls } = await phone(t, {
    result: (body) => {
      if (!body.run) {
        const answer = becameWaiting ? waiting : idle;
        becameWaiting = true; // older run starts waiting just after the page opened
        return { json: answer };
      }
      return { json: body.run === run ? waiting : { ...idle, run: newer.run } };
    },
    reach: () => ({ json: { run, action, state: "done" } }),
  }, [newer, active]);
  await page.getByRole("heading", { name: /Working|check in|Done/ }).first().waitFor();
  await page.waitForTimeout(6500); // more than one list discovery interval
  assert.ok(calls.some((c) => c.name === "reach" && c.body.nonce === nonce),
    "only the newer result was polled: " + JSON.stringify(calls.map((c) => [c.name, c.body.run])));
});
