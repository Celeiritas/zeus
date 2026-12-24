# Open points

Small faults and limits that reviews found and that can wait. None of them installs anything without a yes. Take a line out when it is fixed, and say so in `CHANGELOG.md`.

## Requests and approvals
- **Expiry is checked at the start of an approval, not again at its end.** A request that expires while Janus is asked, or while the typed yes is awaited, is still deployed.
- **A request waiting behind another deploy cannot be declined on the Throne.** Zeus takes the no (`zeus decline <id> --reason <word>`), but the page shows a card without buttons once the yes is given.
- **An older commit whose message comes late still gets a card** when the newer one is deployed already. A yes for it is refused (0.8.4), so the card is useless, not dangerous.
- **Two approved deploys of one program that both wait for a third** may run in the wrong order: nothing keeps their turn (read in the code, not tried).
- **Staged packs have no "already deploying" check.** Asking for a pack that is being installed right now makes a second card.
- **When `main` is set back to an older commit** (a forced push) while a newer request waits, the older commit gets no card at first. Approving the newer one is refused, "no longer on main"; then Check main again asks for the older one.
- **The queue can wait up to 5 seconds** while Zeus asks a program for its version. A decline in that moment waits too.

## After a deploy was cut off
- **A deploy killed right after it wrote what is live** shows as failed in the history, while the same commit is listed as deployed.
- **A deploy that was cut off** raises no alert for Argus and leaves no signed line in the deploys log. The history shows it.
- **Within 2 minutes of a yes whose run was killed,** a new request for that commit is still refused as already deploying.
- **A deploy by 0.8.2 that runs during the update to 0.8.3** shows as cut off after 2 minutes, and may cause a card nobody needs.
- **After going back to 0.8.2,** an older copy of a record that a kill left behind may count again (read in the code, not tried).

## Tests
- **One test needs a machine that is not busy:** `test_a_timeout_and_a_health_failure_also_roll_back` gives a restore one second. It failed now and then on a loaded PC, before and after 0.8.3.
