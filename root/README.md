# root/ – zeus-root (not installed yet)

zeus-root is the small root-side part of Zeus's **root actions** (`docs/design.md` §16, `docs/contract.md` §8): a short, fixed list of scripts that need root (closing a port, restarting a system service), each one run only after the owner touched a passkey on {{PHONE}}.

- `zeus_root/` is the runner and its command line. It is **not** part of the `zeus` package and never imports it. On {{SERVER}} it runs as `/usr/bin/python3 -I` from root-owned files, with the standard library and `cryptography` only. Every path, account, clock and outside command goes through one `Ctx` (`zeus_root/ctx.py`): `Ctx.system()` uses constants only, and tests build their own on temporary folders.
- `canon.py` holds the pure checks: canonical JSON (ASCII only, shared with the key page, not with `zeus/log.py`), strict parsing, base64url, the challenge, key refs and run ids.
- `state.py` is root's own state under `/var/lib/zeus-root` (nonces, counters, the pause, refusal counts, the hourly attention windows, the hourly cap on entries opened, the last flood, limits, the lock, and the nonce store's own short lock); `logs.py` the run log with its hash chain, the result files and the attention lines; `config.py` the config, the fixed list, the keys, owners and labels, and the file rules; `take.py` the hostile take of the inbox and the quarantine.
- `webauthn.py` verifies the phone's assertion for one record, in the order of `docs/design.md` §16.4 step 6 (the signature, then freshness and the spent nonce, all before the counter and BE flag). Marking the nonce used, through the `spend` the runner passes in, is its one side effect: once for every record that reaches it with a nonce of the right shape, whatever the answer, and kept until a day after the last answer that spent it, or, once its signature checked out, until a day after the record's signed `exp` if that is later (`state.spend_nonce`, under the nonce store's own lock; a keep only moves forward), so a record whose signature root checked can never run later when it is sent again as it was, nor the intact record after a spoiled or busy copy inside its 180 s, also with a nonce the gate re-issued; a record with an `exp` more than a day ahead that root refused only before its signature (spoiled, also when refused busy at the lock) while it kept the nonce is the key page's to stop (contract §8b, "Every answer spends the nonce"). Its tests use the W3C WebAuthn Level 3 test vectors (`tests/root_fixtures/w3c-l3-vectors.json`, notice in `W3C-NOTICE.md`) and two assertions from a Chromium virtual authenticator, made once by `tests/root_fixtures/make_chromium_fixtures.mjs` and committed.
- `runner.py` is one start of `zeus-root-run.service` (design §16.4 steps 6-9): root's own files first, waits whose deadline passed, leftovers, the take, then each record (the strict parse, the assertion, the pause, Serve, the limits, at most one script per start, a game, the script's hash) and the run with hold-or-undo-once; a start that finds the lock held answers every record `busy` after checking it up to its signature, within the same hourly cap, and leaves a flood to the next start. `reach.py` is the reach check (the wait on disk, its timer, the check-in before the deadline, the put-back, `reach-tick` and `boot`; a kept or superseded wait marks its file `final` before its line, so a crash never loses or repeats it); `serve.py` reads Tailscale Serve's mapping, the operator and tailscaled's running environment (`TS_PERMIT_CERT_UID`); `games.py` looks for a running game in `/proc`; `cli.py` is the command line (`run`, `reach-tick <run>`, `boot`, `version` so far). Before the script of an entry that can cut the phone off, `reach.arm` writes its reach file, so a start that dies in the script is put back.

- `zeus_root_gate/` is the gate, a program of its own. `server.py` accepts connections, applies the rules of design §16.4 step 5 in their order and ends when idle; `wire.py` reads one request strictly and writes one answer; `who.py` finds out who is asking (the process at the other end, the server's own addresses, `tailscale whois`); `calls.py` holds the six calls of contract §8c; `store.py` the gate's own state; `inbox.py` hands root one whole record; `refusal.py` lists every refusal. It uses `zeus_root`'s pure checks and readers, never the part that loads `cryptography`; `zeus_root` never uses it.
- `units/` holds the systemd files. Nothing in them has to be filled in. `scripts/build-root.sh` builds the two programs (`zeus-root`, `zeus-root-gate`), one file each.

**Nothing here is installed or running.** The slices build it in order: Z2 the checks (Z2a), the runner and reach check (Z2b) and the command line (Z2c, not built yet), Z3 the gate and the units, Z4 the key page, Z5 the installer. Code under `root/` never merges by itself: each slice gets a fresh-context hostile review and the owner's yes in the chat (`CLAUDE.md`).

## What the next slices must provide

**Z2c, the commands**
- `zeus-root enroll` writes the window file of contract §8c (`/run/zeus-root/enrol-window.json`, root:`zeus-root-gate` 640, through `state.write_file`) and removes it when the sitting ends. It makes `sitting` (32 random bytes) and one random user handle per action, keeps the pairing code to itself, and counts the submissions itself as well: the gate's count of 5 and 15 is only the gate's word.
- It reads `/run/zeus-root/enrol/` the hostile way (`take.take` and `take.open_entry`), checks each key's client data (`webauthn.create`, the bytes of `sitting` as the challenge, the exact origin, not framed) and its authenticator data, compares the code, and asks the two questions of design §16.11.
- `take.take` moves entries into `work/`, and any runner start quarantines what it finds there. So `enroll` holds `state.lock` while it takes and reads. It empties `enrol/` when a sitting starts and when it ends: the gate refuses a submission once 20 wait there.
- `keys.json` and `owners.json` must exist from the install on, also empty (`config.save_keys`, `config.save_owners`): root's file rules want both. While `owners.json` holds nobody, the gate answers only `enrol`.
- `pause`, `resume`, `revoke` and `rebind` take `state.lock`. The gate reads root's files at every request, so nothing has to be restarted after them.

**Z4, the key page**
- `POST` with `Content-Type: application/json` and a body of known length (a string, not a stream), and **`credentials: "omit"`**: cookies belong to the host, not the port, so a page on 443 could otherwise fill the request's headers until the gate refuses it (32 KB).
- The checks of `exp` in contract §8b, and the challenge computed again from its own `list.json`. Z5 installs nothing before they are built and tested.
- It polls `result` about once a second (the gate allows 240 calls a minute per device). While the state is `waiting` it sends `reach` again and again; the gate passes on one in 30 s. `reach` takes the **nonce** of that run, so the page keeps the nonce of its last tries in its own storage before it sends `finish`. Without it the phone cannot check in, and the change is put back.
- A `result` with `state: null` means that root has not answered yet. It must not say "Nothing ran" for it.
- For `enrol`: `{}` first, then one try with every key. `publicKey` is `getPublicKey()`, `authenticatorData` is `getAuthenticatorData()`.

**Z5, the installer**
- Tailscale must be 1.94 or newer (Serve to a socket file, by its source; tested with the Serve code of 1.104.0). Refuse an older one.
- Build both programs with `scripts/build-root.sh` and place them at `/usr/local/libexec/zeus-root/zeus-root` and `/usr/local/libexec/zeus-root-gate/zeus-root-gate`, everything root's and not writable by others, as well as the folders above them.
- Install `zeus-root-gate.sysusers.conf` as `/etc/sysusers.d/zeus-root-gate.conf` and `zeus-root.tmpfiles.conf` as `/etc/tmpfiles.d/zeus-root.conf`, run `systemd-sysusers`, then `systemd-tmpfiles --create`, for these two files, in that order.
- **An upgrade** stops `zeus-root-gate.socket` and `zeus-root-run.path` first, replaces each program by a rename, then starts them again: a missing program is started again and again without a pause. It refuses while a file lies in `/var/lib/zeus-root/reach/` (a run that waits), because a changed file shape would stop every start (`reach.DOC_SCHEMA`).
- Enable `zeus-root-gate.socket`, `zeus-root-run.path` and `zeus-root-boot.service`. The other units are never enabled.
- Refuse a list with more than three pairs that can cut the phone off, or raise `TimeoutStartSec=` first: 900 s covers three put-backs in one start (`tests/test_root_units.py` adds it up).
- Map Serve exactly as `serve.mapping_problem` expects it: `/` to the page folder, `/api` to `unix:/run/zeus-root/gate.sock` (`ctx.GATE_SOCKET`). `config.json` has no `gateport`.

## What stays open

What each kind of attacker can still do, after the rules above:
- **A program of the normal user on the server** cannot sign, cannot open the gate's socket or take its place, cannot read the inbox, the keys or root's state, and cannot start a unit. Through Serve's front door it comes from an address of the server and is refused; it can hold four of the gate's twelve places there for five seconds at a time. It can fill a disk; a put-back runs all the same.
- **The gate itself, taken over,** can hold records back, lie about results and the history, send a check-in (so a change that cut the phone off stays), flood the inbox until root pauses, and write a key id into the readable log as a device's name. It cannot start anything: root checks every signature. It cannot stop a put-back.
- **Another login of the tailnet** gets one refusal per request. It can hold four of the twelve places per address for five seconds at a time, so two devices with two addresses each can take them all.
- **A wrong clock** moves a deadline earlier, never later; after a restart a wait gets at most its 10 minutes again. The hourly limits and the pause do trust the clock.

## What only the real server can show

`tests/units/run.sh` runs the units under a real systemd 255 on Ubuntu with a pretend Tailscale. Still to be seen on {{SERVER}}:
- the gate's and the runner's sandbox under its own systemd version and under SELinux, and `/home` and `/usr/local` being links there;
- real Tailscale: that Serve passes requests on as its source says (path, headers, a body with a length), that SELinux lets tailscaled open the gate's socket file, and that the gate's account may ask `tailscale ip` and `tailscale whois`;
- whether 64 MB is enough for the gate plus one `tailscale` command (the test system had no memory limits), and whether `tailscale` runs with `RestrictAddressFamilies=AF_UNIX`;
- the scripts from inside the runner's sandbox: `firewall-cmd` and `systemctl` over D-Bus without a network;
- a real restart in the middle of a wait, and the boot service after the real `firewalld`.

## Tests

`bash tests/run.sh root_canon` (and the other `root_*` tests; `root_gate` is the gate's rules on a real socket, `root_units` reads the units). A test that needs Linux or `cryptography` skips elsewhere, except in CI, where `ZEUS_ROOT_TESTS_REQUIRED=1` turns a skip into a failure. A few tests need root (another account's process, owners in a scratch root) and skip without it, also in CI. `sudo bash tests/units/run.sh` runs the units for real, in half a minute. `sudo bash tests/units/tailscale.sh <tailscaled>` tries, as an ordinary user, to get a real tailscaled to open the gate's socket; run it again before a new Tailscale version is trusted with this.
