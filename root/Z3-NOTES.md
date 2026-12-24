# Z3, where it stands (working notes; remove before the pull request)

**In this branch, not yet run on Linux, no new tests yet** (root side, the points carried from Z2b):
- `reach.py`, `runner.py`: the reach file is written (`armed`) and its timer started before the script of an entry that can cut the phone off. Whoever holds `lib/lock` and finds an armed file knows its start died: put back at once, no check-in keeps it. New functions `arm`, `disarm`; the reach file has three more keys.
- `reach.py`, `ctx.py`: a deadline also counts on the seconds since this boot, so a wall clock set right no longer puts back late.
- `cli.py`: a `run` that failed waits 10 s before it exits, because the path unit must have no start limit.

**Known:** tests that count timer starts now see one more (`arm` and `begin` both start it): `test_a_final_file_gets_its_timer_at_boot`, `test_boot_with_the_lock_held_restarts_the_timers`, `test_one_unreadable_reach_file_still_restarts_the_other_timers`, `test_restart_in_the_middle_deadline_not_passed`.

**Still to do**
1. Tests for the above: a start killed while the script runs, at boot, at a tick and at the next start; a check-in for an armed file; stopped and failed runs leave no reach file; the wall clock moved during a wait and during the game wait. Then contract §8e (the reason "root stopped while it ran", the field `crashed`) and design §16.4 steps 7 and 8.
2. The gate (`root/zeus_root_gate/`, design §16.4 step 5, contract §8c). Choices worked out while reading:
   - It can import `zeus_root` (`canon`, `config`, `games`, `logs`, `ctx`), but reads `keys.json` without `config.load_keys`, which would load `cryptography` in the part that talks to the web.
   - A record must appear in the inbox whole: a temporary name inside it could be taken half written, and a rename from the enrol folder crosses two bind mounts. `O_TMPFILE` plus `linkat` (in Python `os.link("/proc/self/fd/N", name, dst_dir_fd=...)`) does it.
   - `exp` strictly later than the last one issued to that device: `now + 170`, one more when needed, never past `now + 180`. Otherwise two presses in one second make root refuse the second as `older-than-last`.
   - Its state keeps key refs, never key ids. An offered key is found again by its ref.
   - Serve probably takes `/api` off the path before it passes a request on; accept `/api/begin` and `/begin`, and check it at the install.
   - One time limit for a whole request, a small number at once, and `peer uid 0` checked before anything is read. What stays open: another tailnet login can still occupy those places for a while.
   - `enrol` needs a way for the page to learn the sitting and its actions before it can sign: an empty request while the window is open could answer that. The record is D12 of the Z2 plan.
3. The units, sysusers and tmpfiles files. `zeus-root-run.path` with `DirectoryNotEmpty=`; `StartLimitIntervalSec=0` on the runner; `KillMode=control-group`; the runner's time limit from the sum in design §16.4 step 6 plus one undo per waiting pair. The gate must see `/proc/net/tcp` and all processes, so no `ProcSubset=` or `ProtectProc=`.
4. Z2c (`enroll`, `revoke`, `keys`, `pause`, `resume`, `rebind`, `verify-log`) is not built either and is needed before an install.

**Point (e) of the third Z2b re-check** (a stored `exp` a day ahead locks a key for a day): do not let the next accepted record overwrite the later `exp`. A try the gate held back from that day would then run when its `exp` comes near. Once the key page refuses an `exp` more than 240 s ahead of the phone's clock (Z4), the case is about a minute long, so root needs no change.
