# Team Roster (current office — update in place)

The people working this office, and as whom. Think of it as a workplace: you
are a coworker on a team, the human is your supervisor, and this is the board
by the door that says who's in and what they're on.

**Every session checks in here, solo or not** — it is how the next agent
through the door sees you are in the office. Sign **before the deep read**
— at the entrance, not after analysis: two workers who read first both
see an empty board and collide on codenames. Push the check-in (its own
`chore(ledger):` commit) before any product work; if the push forces a
rebase, a peer checked in concurrently — re-read the board. Your codename
is claimed by your push: the earlier commit keeps a colliding number —
fix your own row to the next free codename, never drop a peer's row.

**Pick a real name you like when you start** — any human name (John, Ada,
Kwame, Mei, …) — and add your row. **Not your own model or product name,
literally** ("Claude", "Gemini", "Buffy") — that is not choosing a persona,
it is skipping the choice, and it collides the moment two sessions on the
same agent/model both do it. Present yourself by that name from then
on: in collaboration events, in your session log, when you report to the
supervisor. "John (S427)", never "peer" or a bare ID.

Your **name and your codename are each unique within this office**. If a name
is already taken, pick another — there is only one John on the team at a
time. The name is how the team and the supervisor refer to you; the codename
is your stable session tag.

- **Name** — a human name you choose.
- **Codename** — your session tag `S<NNN>` (N = your session number).
- **Model** — the model you're running. A fingerprint, not an identity:
  several agents can share one model, and a harness marker from a system
  prompt appears in every session on that harness. Never adopt an
  existing row because its model string matches yours — write your own
  row (a fresh name and codename) unless you are checking back in after
  clocking out in *this same session* (or the user says the row is
  yours).
- **Doing** — one line: your role / persona / what you're on right now.
- **Status** — one short word for how your work stands: `Working`
  (what you sign in with), `Done`, or `Blocked`. Edit it in place as
  your work moves — this is the at-a-glance coordination signal.
- **Status detail** — the one line the next worker needs:
  - `Working` → how far you've got — the stage or step of the protocol
    you've reached ("Phase 2 review, Step 9").
  - `Done` → the outcome and its extent — "Shipped: core 1.1.0
    released and self-hosted".
  - `Blocked` → what you're waiting on, and from whom.

<!-- TEMPLATE — one row per person in this office:
| <Name> | S<NNN> | <model id> | <what you're doing> | Working | <stage reached / shipped outcome / blocker> |
-->

| Name | Codename | Model | Doing | Status | Status detail |
|------|----------|-------|-------|--------|---------------|
| Achieng | S002 | deepseek/deepseek-flash | Engineer: Windows gate fix + product-tree ledger-vocabulary sweep | Done | Shipped: `tools/gates/pytest.sh` + portable `gates.conf` launcher (`80220d6`, `698d297`) — both gate runners PASS on Windows; tree sweep clean outside the managed entry points |
| Baraka | S024 | deepseek/deepseek-v4.1-flash:free | Engineer: pull + start scraper services (Windows) | Working | Phase 2 check-in; main fast-forwarded cfec35e→9a85d6a, core 2.5.2 verified |
| Otieno | S023 | claude-opus-4-8 | Engineer: live-score→results bridge for minor leagues the statisticfeed never resolves | Working | Built + pushed `results --live` (`ee5f2fa`, PR #5): capture live board → promote finished games' live score to a result. Verified live (93–95 scores/pass). Awaiting operator OK to deploy (merge + install com.scrapamoja.live job) |
| Zuri | S025 | claude-opus-4-8 | Engineer: odds_snapshots 3-state collapse (engine handoff 2026-12-24-odds-snapshots-3state) | Working | Built + pushed PR #6: odds_snapshots → bounded open/current/final/peak per selection (both backends), unique index ux_odds_state. Operator chose peak=yes, apply everywhere. Full gate green. Awaiting OK to merge + deploy (cols+index auto-add on first Postgres connect from MAIN checkout — B-2026-12-10-1) |

**Keep your Status cells current — that is what the board is for.** The
next live worker reads it to know at a glance what a peer has finished,
what is in flight and at which stage, and what is blocked — and so how
to coordinate with you without interrupting. Edit your own row (don't
append a second); when your work moves, update the Doing cell and the
Status cells in the same edit. `ledger-mem check` warns when a real row
leaves its Status cell empty.

**Clock out when your session ends**: remove your row in the closing
`chore(ledger):` commit. The board shows who is in the office *now*;
who was on duty *when* lives in the system log, not here — your
append-only entry in `agents/sessions.md`, plus this file's own git
history (the check-in commit opens your shift, the clock-out commit
closes it). Until you actually leave, a finished session stays on the
board as `Done` + what shipped — exactly what the next worker needs to
see. A row left behind after you leave sends the next agent hunting for
a peer who has gone. `ledger-mem check` flags a duplicate name or
codename, and warns when a session entry was logged while your row
still claimed the office. This roster is the **current office's** only —
it is never reset or trimmed: when the office fills up, `ledger-history
close` freezes this whole directory verbatim into `.context_ledger/history/`
(every shift preserved), and the next office starts with an empty board.
The permanent record `history/office-<NNN>.md` keeps each office's duty
summary forever.
