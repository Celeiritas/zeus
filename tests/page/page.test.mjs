// tests/page/page.test.mjs - the key page in Chromium, with a virtual fingerprint reader, against the real gate, runner and
// scripts (server.py). Run by tests/page/run.sh. A small HTTPS server here plays Tailscale Serve: the page folder at /, the
// gate's socket file at /api, with the headers Serve sets. h.example is a placeholder; nothing leaves the machine.
//   PICTURES=<folder>  also saves a picture of every state at 360 and 412 px, light and dark.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import http from "node:http";
import https from "node:https";
import net from "node:net";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { extname, join } from "node:path";
import { createInterface } from "node:readline";
import { after, before, beforeEach, test } from "node:test";
import { fileURLToPath } from "node:url";

const REPO = fileURLToPath(new URL("../../", import.meta.url)), PAGE = join(REPO, "root/page");
const { chromium } = createRequire(join(process.env.PLAYWRIGHT_FROM || REPO, "package.json"))("playwright");
const ORIGIN = "https://h.example:4443", OUT = process.env.PICTURES;
const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
  ".txt": "text/plain; charset=utf-8", ".json": "application/json" };
const CLOSE = "Close the media ports to the apartment network", BT = "Restart Bluetooth on the server";

let py, serve, proxy, browser, ctx, page, cdp, down = false, tamper = null, socket, listFile, spki, tmp, calls = [], problems = [];

const waiting = [];
function root(cmd, args = {}) {
  return new Promise((ok, no) => {
    waiting.push((o) => ("error" in o ? no(new Error(o.error)) : ok(o.ok)));
    py.stdin.write(JSON.stringify({ do: cmd, ...args }) + "\n");
  });
}

function startPython() {
  py = spawn(process.env.PYTHON || "python3", ["-u", join(REPO, "tests/page/server.py")], { stdio: ["pipe", "pipe", "inherit"] });
  createInterface({ input: py.stdout }).on("line", (l) => waiting.shift()(JSON.parse(l)));
}

function answer(req, res) {
  if (down) return req.socket.destroy();
  if (req.url.startsWith("/api/")) {
    const headers = { ...req.headers };
    for (const k of Object.keys(headers)) if (/^(tailscale-|x-forwarded-|forwarded)/.test(k)) delete headers[k];
    Object.assign(headers, { "x-forwarded-for": "192.0.2.9", "tailscale-user-login": "owner@example.com" });
    calls.push({ name: req.url.slice(5), headers });
    const chunks = [];
    req.on("data", (c) => chunks.push(c)).on("end", () => {
      const body = Buffer.concat(chunks);
      calls.at(-1).body = body.toString();
      const up = http.request({ socketPath: socket, path: req.url.slice(4), method: req.method, headers }, (r) => {
        const got = [];
        r.on("data", (c) => got.push(c)).on("end", () => {
          let data = Buffer.concat(got);
          if (tamper) { const t = tamper(req.url.slice(5), data.toString()); if (t !== undefined) data = Buffer.from(t); }
          res.writeHead(r.statusCode, { "content-type": r.headers["content-type"] });
          res.end(data);
        });
      });
      up.on("error", () => res.writeHead(502).end());
      up.end(body);
    });
    return;
  }
  const name = req.url === "/" ? "/index.html" : req.url.split("?")[0];
  const file = { "/list.json": listFile, "/words.txt": join(REPO, "root/zeus_root/words.txt") }[name] || join(PAGE, name);
  try {
    const data = readFileSync(file);
    res.writeHead(200, { "content-type": TYPES[extname(name)] || "application/octet-stream" });
    res.end(data);
  } catch { res.writeHead(404).end(); }
}

before(async () => {
  tmp = mkdtempSync(join(tmpdir(), "keypage."));
  execFileSync("openssl", ["req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "2",
    "-subj", "/CN=h.example", "-addext", "subjectAltName=DNS:h.example", "-keyout", join(tmp, "k.pem"), "-out", join(tmp, "c.pem")], { stdio: "ignore" });
  const der = execFileSync("sh", ["-c", `openssl x509 -in ${tmp}/c.pem -pubkey -noout | openssl pkey -pubin -outform der`]);
  spki = createHash("sha256").update(der).digest("base64");
  startPython();
  ({ socket, list: listFile } = await root("hello"));
  serve = https.createServer({ key: readFileSync(join(tmp, "k.pem")), cert: readFileSync(join(tmp, "c.pem")) }, answer);
  await new Promise((r) => serve.listen(0, "127.0.0.1", r));
  // the browser's only way out is this proxy, which knows one address: nothing it asks for can leave the machine
  proxy = http.createServer((_, res) => res.writeHead(403).end());
  proxy.on("connect", (req, sock) => {
    if (req.url !== "h.example:4443") return sock.end("HTTP/1.1 403 no\r\n\r\n");
    const up = net.connect(serve.address().port, "127.0.0.1", () => { sock.write("HTTP/1.1 200 ok\r\n\r\n"); up.pipe(sock).pipe(up); });
    up.on("error", () => sock.destroy());
    sock.on("error", () => up.destroy());
  });
  await new Promise((r) => proxy.listen(0, "127.0.0.1", r));
  browser = await chromium.launch({ proxy: { server: "http://127.0.0.1:" + proxy.address().port },
    args: [`--ignore-certificate-errors-spki-list=${spki}`] });
  await newPhone();
  await register();
});
after(async () => {
  await browser?.close();
  serve?.closeAllConnections();
  serve?.close();
  proxy?.closeAllConnections();
  proxy?.close();
  py?.stdin.end();
  if (tmp) rmSync(tmp, { recursive: true });
});
beforeEach(async () => {
  down = false; tamper = null; calls = []; problems = [];
  await root("root", { on: true });
  await root("forget_tries");                              // the gate allows 10 tries in 10 minutes: each test has its own
  await finger(true);
});

async function newPhone(opts = {}) {
  await ctx?.close();
  ctx = await browser.newContext({ viewport: { width: 412, height: 860 }, hasTouch: true, isMobile: true, ...opts });
  // Chromium's virtual reader makes only three passkeys in its storage and the list has five. So here they are made without
  // it, and register() puts them there afterwards. Every other option stays the page's own.
  await ctx.addInitScript(() => {
    if (!window.CredentialsContainer) return;
    const real = CredentialsContainer.prototype.create;
    window.madeWith = []; window.madeFor = {};
    CredentialsContainer.prototype.create = async function (o) {
      const p = o.publicKey;
      window.madeWith.push(JSON.stringify(p.authenticatorSelection));
      const c = await real.call(this, { publicKey: { ...p, authenticatorSelection: { ...p.authenticatorSelection, residentKey: "discouraged" } } });
      window.madeFor[btoa(String.fromCharCode(...new Uint8Array(c.rawId)))] = btoa(String.fromCharCode(...p.user.id));
      return c;
    };
  });
  page = await ctx.newPage();
  page.on("console", (m) => { if (m.type() === "error") problems.push(m.text()); });
  page.on("pageerror", (e) => problems.push(String(e)));
  cdp = await ctx.newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  const { authenticatorId } = await cdp.send("WebAuthn.addVirtualAuthenticator", { options: { protocol: "ctap2", transport: "internal",
    hasResidentKey: true, hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true,
    defaultBackupEligibility: true, defaultBackupState: true } });
  ctx.authenticator = authenticatorId;
}
const finger = (ok) => cdp.send("WebAuthn.setUserVerified", { authenticatorId: ctx.authenticator, isUserVerified: ok });
const heading = () => page.locator("h1").innerText();
// index.html itself starts with the heading "Zeus" over "Opening…": that is not the first screen yet.
const shows = (text, timeout = 8000) => page.locator("main:not(:has-text('Opening…')) h1", { hasText: text }).waitFor({ timeout }).catch(async () => {
  throw new Error(`not shown: "${text}", but: ${(await page.locator("body").innerText()).slice(0, 600)}\n${problems.join("\n")}`);
});
const open = async (hash = "") => { await page.goto("about:blank"); await page.goto(ORIGIN + "/" + hash); };
const main = () => page.locator("button.main");
const press = async (name) => page.getByRole("button", { name, exact: false }).first().click();
async function confirm(hash) {
  await open(hash);
  await page.locator("button.main[aria-disabled=false]").waitFor({ timeout: 8000 });
  await main().click();
}
const outcomes = async () => (await root("lines")).map((l) => l.outcome);
const desk = async (text) => { for (let i = 0; i < 100; i++) { const d = await root("desk"); if (d.said.join("\n").includes(text)) return d; await new Promise((r) => setTimeout(r, 50)); } throw new Error("the PC never said: " + text); };

async function picture(name) {
  if (!OUT) return;
  mkdirSync(OUT, { recursive: true });
  const size = page.viewportSize();
  for (const scheme of ["light", "dark"]) for (const width of [360, 412]) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.setViewportSize({ width, height: 780 });
    await page.screenshot({ path: join(OUT, `${name}-${width}-${scheme}.png`), fullPage: true });
  }
  await page.emulateMedia({ colorScheme: null });
  await page.setViewportSize(size);
}

/** What every screen must be: no sideways scroll, targets of 44 px, text of 14 px, one heading that has the focus, contrast. */
async function decent(name) {
  for (const width of [320, 360, 412]) {
    await page.setViewportSize({ width, height: 780 });
    const bad = await page.evaluate(() => {
      const out = [];
      if (document.documentElement.scrollWidth > document.documentElement.clientWidth) out.push("scrolls sideways");
      for (const e of document.querySelectorAll("button,input,a")) { const r = e.getBoundingClientRect(); if (r.height < 44 || r.width < 44) out.push("small target: " + e.textContent); }
      const lum = (c) => { const v = c.match(/[\d.]+/g).slice(0, 3).map((x) => { x /= 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; }); return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]; };
      for (const e of document.querySelectorAll("main *")) {
        if (![...e.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) continue;
        const s = getComputedStyle(e);
        if (parseFloat(s.fontSize) < 14) out.push("small text: " + e.textContent);
        let b = e; while (b && getComputedStyle(b).backgroundColor === "rgba(0, 0, 0, 0)") b = b.parentElement;
        const [x, y] = [lum(s.color), lum(getComputedStyle(b).backgroundColor)].sort((p, q) => q - p);
        if ((x + 0.05) / (y + 0.05) < 4.5) out.push("low contrast: " + e.textContent);
      }
      if (document.querySelectorAll("h1").length !== 1) out.push("not one heading");
      if (/\[object|undefined|null|NaN|\{\{/.test(document.body.innerText)) out.push("not words: " + document.body.innerText.match(/.{0,30}(\[object|undefined|null|NaN|\{\{).{0,30}/)[0]);
      if (document.querySelector("main").children.length < 2) out.push("an empty screen");
      return out;
    });
    assert.deepEqual(bad, [], `${name} at ${width} px`);
  }
  await page.setViewportSize({ width: 412, height: 860 });
}
async function screen(name) {
  await decent(name);
  await page.emulateMedia({ colorScheme: "dark" });
  await decent(name + ", dark");
  await page.emulateMedia({ colorScheme: null });
  await picture(name);
}

async function register() {
  await root("enroll");
  await root("answer", { text: "" });
  const code = (await desk("The pairing code is")).said.join("\n").match(/^ {4}(\d{3} \d{3})$/m)[1];
  await open();
  await shows("Set up this phone");
  await screen("setup");
  await page.getByLabel("Pairing code").fill("999 999" === code ? "999 998" : "999 999");
  await main().click();
  await shows("Now look at the PC");
  await desk("the pairing code is wrong");
  await press("the code is wrong");
  await page.getByLabel("Pairing code").fill(code);
  await press("Go on");
  await shows("Now look at the PC");
  assert.deepEqual([...new Set(await page.evaluate(() => window.madeWith))],
    ['{"authenticatorAttachment":"platform","residentKey":"required","userVerification":"required"}']);
  await store(await page.evaluate(() => window.madeFor));
  const words = await page.locator(".words").innerText();
  await screen("setup-words");
  await desk("Is this your phone");
  await root("answer", { text: "yes" });
  const said = (await desk("exactly these words")).said.join("\n");
  assert.ok(said.replace(/ +/g, " ").includes(words), "the PC shows the phone's words: " + words);
  await root("answer", { text: "yes" });
  await desk("Registered");
  assert.equal((await root("keys")).length, 5);
}

test("the check of every key", async () => {
  await press("Check the keys");
  await shows("The keys of this phone");
  await page.getByRole("button", { name: BT }).click();
  await page.getByText("Works", { exact: true }).waitFor({ timeout: 8000 });
  await screen("keys");
  assert.equal((await outcomes()).at(-1), "key-checked");
  await page.evaluate(() => localStorage.removeItem("zeus-root/keys"));
  await press("Back to the list");
  await shows("Zeus");
  await press("Check the keys");
  await press("Look for them");
  await page.getByRole("button", { name: CLOSE }).waitFor();
  assert.deepEqual(problems, problems.filter((p) => /409|404/.test(p)));     // Chrome notes every refusal in its console
});

test("the first screen, and a restart from it", async () => {
  await open();
  await shows("Zeus");
  await screen("home");
  await press(BT);
  await shows(BT);
  assert.equal(await main().getAttribute("aria-disabled"), "true");
  await screen("ask-restart");
  await open("#close-media-lan");
  await shows(CLOSE);
  await page.locator("button.main[aria-disabled=false]").waitFor();
  await screen("ask-close");
  await open("#restart-bluetooth");
  await page.locator("button.main[aria-disabled=false]").waitFor();
  await main().click();
  await shows("Done");
  await screen("done");
  assert.equal((await outcomes()).at(-1), "done");
  await press("Back to the list");
  await page.locator(".run", { hasText: BT }).first().waitFor();
});

test("every action shows all of its words, exactly as root's list has them", async () => {
  const { actions } = JSON.parse(readFileSync(listFile, "utf8"));
  for (const a of actions) {
    await open("#" + a.id);
    await shows(a.title);
    const rows = await page.locator("dl.change").evaluate((dl) => [...dl.children].map((e) => e.textContent));
    assert.deepEqual(rows, a.changes.flatMap(([what, before, after]) => [what, before ? before + " → " + after : after]), a.id);
    const text = await page.locator("main").innerText(), undo = actions.find((u) => u.id === a.undo);
    assert.equal(await main().innerText(), a.button);
    assert.equal(text.includes("put back by itself after 10 minutes"), a.can_cut_you_off);
    assert.equal(text.includes("while a game runs"), a.game_check);
    if (undo) assert.ok(text.includes(undo.title));
    else if (a.kind !== "check") assert.ok(text.includes("nothing to undo"));
    await decent(a.id);
  }
});

test("the requests are what the gate wants, without cookies", async () => {
  await ctx.addCookies([{ name: "elaia", value: "x".repeat(3000), url: ORIGIN }]);
  await open();
  await shows("Zeus");
  assert.ok(calls.length >= 3);
  for (const c of calls) {
    assert.equal(c.headers.origin, ORIGIN);
    assert.equal(c.headers["sec-fetch-site"], "same-origin");
    assert.equal(c.headers.cookie, undefined);
    assert.ok(c.headers["content-length"]);
  }
  await ctx.clearCookies();
});

test("closing the ports: the check-in, then the undo", async () => {
  await root("root", { on: false });
  await confirm("#close-media-lan");
  await shows("Working");
  assert.match(await page.locator("main").innerText(), new RegExp(CLOSE + "[^]*Handed over"));
  await screen("working");
  await root("root", { on: true });
  await shows("Done");
  assert.ok((await page.locator("main").innerText()).includes("still answers this phone"));
  await screen("done-kept");
  const line = (await root("lines")).at(-1);
  assert.deepEqual([line.action, line.outcome, line.reach], ["close-media-lan", "done", "kept"]);
  await press("Open the 3 ports");
  await shows("Open the media ports");
});

test("the phone is cut off: the page says so, and an opening within the time checks in", async () => {
  await root("script", { action: "close-media-lan", body: "echo ZEUS_STEP=1/1 Closing\necho ZEUS_STAGE=change" });
  await confirm("#close-media-lan");
  await shows("Working");
  down = true;                                             // before the check-in could go out
  await shows("does not answer", 12000);
  await screen("silent-after-a-change");
  await page.goto("about:blank");                          // the owner leaves the page, comes back later
  down = false;
  await page.goto(ORIGIN + "/");
  await shows("Done");
});

test("no sign from the phone: put back", async () => {
  await root("script", { action: "close-media-lan", body: "echo ZEUS_STAGE=change" });
  await root("root", { on: false });
  await confirm("#close-media-lan");
  await shows("Working");
  // as another browser of the same phone, which does not know the nonce and so cannot check in
  const run = await page.evaluate(() => JSON.parse(localStorage.getItem("zeus-root/tries"))[0].run);
  await open();                                            // a moment too early: the page still finds its own try
  await shows("Working");
  await page.evaluate(() => localStorage.removeItem("zeus-root/tries"));
  await page.goto("about:blank");
  await root("root", { on: true });
  while (!(await root("waiting")).includes(run)) await new Promise((r) => setTimeout(r, 50));
  await page.waitForTimeout(300);
  await open();
  await shows("still has to check in");
  assert.match(await page.locator("main").innerText(), /did not start this change.*put back at/s);
  await screen("waiting");
  await root("forward", { seconds: 601 });
  await shows("Put back");
  await screen("put-back");
  assert.equal((await root("lines")).find((l) => l.run === run).reach, "undone");
  await confirm("#restart-bluetooth");                     // the server's clock is 10 minutes ahead now: the page signs nothing
  await shows("Stopped");
  assert.match(await page.locator("main").innerText(), /clocks.*Nothing ran/);
  await root("forward", { seconds: -601 });
});

test("refused, stopped, failed", async () => {
  await root("pause", { on: true });
  await confirm("#restart-bluetooth");
  await shows("Refused");
  assert.match(await page.locator("main").innerText(), /paused for now. Nothing ran/);
  await screen("refused");
  await root("pause", { on: false });
  await root("script", { action: "restart-bluetooth", body: "exit 2" });
  await confirm("#restart-bluetooth");
  await shows("Stopped");
  await screen("stopped");
  await root("script", { action: "restart-bluetooth", body: "echo ZEUS_STAGE=change; exit 3" });
  await confirm("#restart-bluetooth");
  await shows("Failed");
  await screen("failed");
  await root("script", { action: "restart-bluetooth", body: "echo ZEUS_STAGE=change" });
});

test("the server does not answer, then it does", async () => {
  await page.goto(ORIGIN + "/");
  await shows("Zeus");
  down = true;
  await press("Check the keys");
  await press("Back to the list");
  await shows("The server does not answer");
  await screen("silent");
  down = false;
  await shows("Zeus", 9000);                               // by itself
});

test("no fingerprint: nothing leaves the phone", async () => {
  await finger(false);
  await confirm("#restart-bluetooth");
  await shows("Stopped", 15000);
  assert.match(await page.locator("main").innerText(), /no fingerprint.*Nothing ran/s);
  assert.ok(!calls.some((c) => c.name === "finish"));
});

test("a lying gate gets no signature", async () => {
  const cases = { "another challenge": (o) => ({ ...o, challenge: "A".repeat(43) }), "another host": (o) => ({ ...o, rpId: "example" }),
    "no keys": (o) => ({ ...o, allowCredentials: [] }), "days ahead": (o) => ({ ...o, exp: o.exp + 86400 }) };
  for (const [what, change] of Object.entries(cases)) {
    tamper = (name, data) => (name === "begin" ? JSON.stringify(change(JSON.parse(data))) : undefined);
    calls = [];
    await confirm("#restart-bluetooth");
    await shows("Stopped");
    assert.match(await page.locator("main").innerText(), /Nothing ran/, what);
    assert.ok(!calls.some((c) => c.name === "finish"), what);
  }
});

test("the button: a second of reading, all of it, and again after the page was away", async () => {
  await open("#restart-bluetooth");
  await shows(BT);
  await main().click({ force: true });
  assert.equal(await heading(), BT);
  await page.locator("button.main[aria-disabled=false]").waitFor();
  await page.evaluate(() => window.dispatchEvent(new Event("blur")));
  await main().click({ force: true });
  assert.equal(await heading(), BT);
  assert.ok(!calls.some((c) => c.name === "begin"));
  await page.evaluate(() => document.querySelector("button.main").click());               // a script's click never counts
  assert.equal(await heading(), BT);
  await page.setViewportSize({ width: 320, height: 260 });
  await open("#restart-bluetooth");
  await shows(BT);
  await page.waitForTimeout(1800);
  assert.equal(await main().getAttribute("aria-disabled"), "true");
  assert.match(await page.locator("#note").innerText(), /Scroll down/);
  for (let y = 0; y < 1200; y += 120) { await page.evaluate((t) => window.scrollTo(0, t), y); await page.waitForTimeout(130); }
  await page.locator("button.main[aria-disabled=false]").waitFor({ timeout: 4000 });
  await page.setViewportSize({ width: 412, height: 860 });
});

test("a press that began too early does not count", async () => {
  await open("#restart-bluetooth");
  await shows(BT);
  await main().hover();
  await page.mouse.down();
  await page.locator("button.main[aria-disabled=false]").waitFor();
  await page.mouse.up();
  await page.waitForTimeout(200);
  assert.equal(await heading(), BT);
  assert.ok(!calls.some((c) => c.name === "begin"));
});

test("only with the keyboard, and what a screen reader hears", async () => {
  await open("#restart-bluetooth");
  await shows(BT);
  assert.equal(await page.evaluate(() => document.activeElement.tagName), "H1");
  await page.locator("button.main[aria-disabled=false]").waitFor();
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.className), "main");
  assert.notEqual(await page.evaluate(() => getComputedStyle(document.activeElement).outlineStyle), "none");
  await page.keyboard.press("Enter");
  await shows("Done");
  assert.match(await page.locator("#live").innerText(), /^Done\./);
  const tree = await page.locator("main").ariaSnapshot();
  assert.match(tree, /heading "Done"/);
  assert.match(tree, /button "Back to the list"/);
});

test("nothing moves on a press", async () => {
  await open("#restart-bluetooth");
  await page.locator("button.main[aria-disabled=false]").waitFor();
  const box = () => page.evaluate(() => [...document.querySelectorAll("main > *")].map((e) => { const r = e.getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; }));
  const before = await box();
  await main().hover();
  await page.mouse.down();
  assert.deepEqual(await box(), before);
  await page.mouse.move(5, 5);
  await page.mouse.up();
  assert.equal(await page.evaluate(() => [...document.querySelectorAll("*")].filter((e) => { const s = getComputedStyle(e); return s.animationName !== "none" || s.transitionDuration !== "0s"; }).length), 0);
});

test("framed, opened by another page, or with a changed address: it does nothing", async () => {
  await page.goto(ORIGIN + "/icon.svg");
  await page.goto("about:blank");
  const other = await ctx.newPage();
  await other.goto(ORIGIN + "/words.txt");
  await other.evaluate(() => { const f = document.createElement("iframe"); f.src = "/#restart-bluetooth"; document.body.append(f); });
  await other.frameLocator("iframe").getByText("inside another page").waitFor();
  const [popup] = await Promise.all([ctx.waitForEvent("page"), other.evaluate(() => { window.open("/#restart-bluetooth"); })]);
  await popup.getByText("Another page opened this one").waitFor();
  assert.equal(await popup.getByRole("button").count(), 0);
  await popup.close();
  await other.close();
  calls = [];
  await open("#restart-bluetooth");
  await page.locator("button.main[aria-disabled=false]").waitFor();
  await page.evaluate(() => { location.hash = "close-media-lan"; });
  await shows("The address changed");
  await screen("address-changed");
  assert.ok(!calls.some((c) => c.name === "begin"));
  await open("#no-such-action");
  await shows("Stopped");
});

test("without storage it signs nothing", async () => {
  await page.addInitScript(() => { Storage.prototype.setItem = () => { throw new Error("full"); }; });
  await confirm("#restart-bluetooth");
  await shows("Stopped");
  assert.match(await page.locator("main").innerText(), /storage/);
  assert.ok(!calls.some((c) => c.name === "finish"));
});

/** Put the reader's keys into its storage, as a phone does it itself: only then does it give the user handle back. */
async function store(users) {
  const { credentials } = await cdp.send("WebAuthn.getCredentials", { authenticatorId: ctx.authenticator });
  for (const c of credentials) {
    await cdp.send("WebAuthn.removeCredential", { authenticatorId: ctx.authenticator, credentialId: c.credentialId });
    await cdp.send("WebAuthn.addCredential", { authenticatorId: ctx.authenticator, credential: { credentialId: c.credentialId, rpId: "h.example",
      privateKey: c.privateKey, signCount: c.signCount, isResidentCredential: true, userHandle: users[c.credentialId] ?? c.userHandle,
      backupEligibility: true, backupState: true } });
  }
}
