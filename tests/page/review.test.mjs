// Key-page recovery. No server, credentials or external traffic. Every request is intercepted.
// Run from the repo with node --test tests/page/review.test.mjs or via bash tests/page/run.sh.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { checkWords, runId } from "../../root/page/core.js";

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
  return { page, calls };
}

// A terminal already asking for the words has no timeout. Test both loss of storage and expiry.
for (const age of [3601, null]) {
  test("no gate prose during PC confirmation " + (age ? "after an hour" : "without a setup marker"), async (t) => {
    const marker = "Untrusted sample label";
    const { page } = await phone(t, {
      history: () => ({ json: { lines: [{ run, action, outcome: "done", label: marker }], unsolved: [] } }),
    }, [], age);
    await page.locator("li.run").waitFor();
    assert.ok(!(await page.locator("body").innerText()).includes(marker), "a free-form gate label reached the page");
  });
}

for (const newer of [true, false]) {
  test("resume a running change before setup despite " + (newer ? "a later cancelled try" : "a transient 503"), async (t) => {
    let first = true;
    const { page, calls } = await phone(t, {
      result: (body) => {
        if (!body.run) return { json: idle };
        if (body.run !== run) return unknown;
        if (!newer && first) { first = false; return busy; }
        return { json: { run, action, state: "running", steps: [] } };
      },
      enrol: () => ({ json: setup }),
    }, newer ? [cancelled, active] : [active]);
    await page.getByText(/Set up this phone|The server is doing it now/).first().waitFor();
    assert.equal(await page.getByText("Set up this phone").count(), 0, "a pending run was hidden by setup");
    assert.ok(calls.some((c) => c.name === "result" && c.body.run === run));
  });
}

test("once a wait is known, history failure cannot prevent check-in", async (t) => {
  let discovered = false;
  const { page, calls } = await phone(t, {
    result: (body) => {
      if (body.run) return body.run === run ? { json: waiting } : unknown;
      if (discovered) return { json: waiting };
      discovered = true;
      return { json: idle };
    },
    history: () => null, // lost connection on just this endpoint
    reach: () => ({ json: { run, action, state: "done" } }),
  }, [cancelled, active]);
  await page.getByRole("heading", { name: /does not answer|Done/ }).first().waitFor();
  assert.ok(calls.some((c) => c.name === "reach" && c.body.nonce === nonce),
    "no check-in after the second result query found a wait");
});

test("a persistent wait offers a way back even in the browser holding the nonce", async (t) => {
  const { page } = await phone(t, { result: () => ({ json: waiting }), reach: () => ({ json: waiting }) }, [active]);
  await page.getByRole("heading", { name: /still has to check in/ }).waitFor();
  await page.evaluate(() => {
    const original = performance.now.bind(performance);
    performance.now = () => original() + 45000;
  });
  // Observe a full polling interval after the jump, including the rendering of the response.
  for (let n = 0; n < 2; n++) await page.waitForResponse(origin + "/api/reach");
  const back = page.getByRole("button", { name: /Back to the list/i });
  assert.equal(await back.count(), 1, "the owner is trapped on the waiting screen");
  await back.click();
  await page.getByRole("heading", { name: "Zeus", exact: true }).waitFor();
});

test("a lost enrollment response leaves the correct five words recoverable", async (t) => {
  let submission;
  const { page } = await phone(t, {
    result: () => refuse(403, "This login may not use the key page."),
    enrol: (body) => {
      if (submission) return closed; // the PC accepted the first submission and closed its window
      if (!body.keys) return { json: setup };
      submission = body;
      return null;
    },
  });
  await page.getByLabel("Pairing code").fill("123456");
  await page.evaluate(() => {
    navigator.credentials.create = async () => ({ rawId: new Uint8Array(32), response: {
      clientDataJSON: new Uint8Array(9), getPublicKey: () => new Uint8Array(9),
      getPublicKeyAlgorithm: () => -7, getAuthenticatorData: () => new Uint8Array(9),
    } });
  });
  await page.getByRole("button", { name: /Make 1 key/ }).click();
  await page.locator(".words, button:has-text('Go on'), button:has-text('Show the five words')").first().waitFor();
  assert.ok(submission, "the enrollment was never submitted");
  const words = await checkWords(setup.sitting, submission.keys.map((k) => ({ ...k, userId: setup.actions[0].userId })),
    readFileSync(files.get("/words.txt"), "utf8").trim().split("\n"));
  // Reopen while the PC waits. The six digits must not be needed again.
  await page.reload();
  await page.locator(".words, main h1:has-text('Refused'), button:has-text('Show the five words')").first().waitFor();
  const show = page.getByRole("button", { name: /Show the five words/ });
  if (await show.count()) await show.click();
  assert.deepEqual(await page.locator(".words span").allTextContents(), words, "the PC is waiting for these words");
});
