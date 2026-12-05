# 09 — Run and task-flow state machines (and where the time goes)

This document is **derived from code and runs**, not from the prose in `02` or `05`. It has three
layers: the run-level state machine (§1), one small machine per task family (§2), and the complete
failure/recovery table (§3). §4 is the measured timing evidence and the optimisation shortlist.

Legend, following `07-navigation-map.md`: ✅ observed on the device · ⬜ inferred from code ·
❓ unknown. A diagram that is partly inferred says which part. Every state and every arrow cites a
`file:line` or a run id. A transition nobody can point at is not in a diagram.

Sources are `origin/main` at `0e0e0f4` (2026-12-03). The runs are the named volume `runs`, copied
with:

```sh
docker compose run --rm --no-deps --entrypoint sh collector -c 'cat /app/runs/<id>/summary.md'
```

The timing evidence in §4 uses the six most recent runs that dispatched at least one task:
`20261201T100728Z`, `20261202T100653Z`, `20261203T101629Z`, `20261203T103804Z`,
`20261203T123115Z`, `20261203T124039Z`.

> **Read the report status and the night separately.** `Status: completed` means the walk ended
> without a run-level failure; it does **not** mean the day is closed. All six runs below are
> `completed` or `failed` while their `Night:` line is **open** because the roster was
> incomplete or a claimable task failed. The decision is `_night_record()`
> (`runner/engine.py:4471-4521`), not the status line.

## 1. Run-level state machine

### 1.1 What the engine actually walks

The public chain in `02-architecture.md` is a useful overview but not the exact order. The engine
does this, and the diagram follows it:

1. `cli.py` takes the exclusive `run.lock` before `run_once()` touches adb
   (`cli.py:124-140`, `runner/lock.py:159-181`).
2. Hygiene connects/wakes the device, checks the keyguard, pins portrait, keeps the screen awake
   and warm-starts `FirstActivity` with a 10 s settle (`runner/engine.py:1136-1137`,
   `runner/device.py:212-302`; defaults `AECOINS_APP_SETTLE_SECONDS=10 s`,
   `AECOINS_SETTLE_SECONDS=1 s` at `runner/config.py:163-166`).
3. Start normalisation resets a non-coins first frame to the known-good coins page
   (`runner/engine.py:1159-1167`, `_normalise_start()` at `5551-5598`). Known-good means the
   structural identity `Coins` + `Daily coins` + a wallet balance line (or the staged old
   `Coins credits to redeem` row), not a rotating promo row (`tasks/surface.py`, #215).
4. The first run of a local day forces and proves a reload when the **pre-normalisation** frame
   was already a known-good coins page, with one optional cold start
   (`runner/engine.py:1168-1183`, `_refresh_day_boundary()` at `5405-5501`). A dirty start that
   `_normalise_start()` has to reset skips this reload; that path-only gap is recorded in §3.3 and
   follow-up [#210](https://github.com/alexmi256/aliexpress-coins/issues/210).
5. `balance-before` is read **before** discovery; `_record_balance_before()` itself uses the
   bounded shortcut return (`runner/engine.py:1184-1192`, `5234-5284`).
6. Discovery fires the shortcut and, on that first fire only, the additive widget visit; it opens
   the boost sheet, proves the list is at its top, reads the roster and applies the one warm re-entry
   when the sheet is empty (`runner/engine.py:1193-1198`, `tasks/discovery.py:3244-3262`; widget hook
   `runner/engine.py:1074-1107`). A read that cannot prove its top is `scroll_start_unconfirmed`
   and cannot close the night (#221).
7. The walk samples the rotating sheet into a union, reconciles claimed badges and settles split
   cards, then selects a row by cost order (`runner/engine.py:1263-1336`, `1397-1587`,
   `_CATEGORY_COST` at `841-849`).
8. The row crosses `DispatchGate` (`runner/engine.py:3126-3132`, `tasks/dispatch.py:130-173`), is
   dispatched to its executor (`runner/engine.py:2732-2799`), verified and recorded
   (`1684-1711`).
9. A retryable failure is reset to the known-good page and re-read before one retry; a terminal
   failure is blocked, settled or blacklisted (`3171-3501`, `4209-4249`).
10. The walk ends on an exhausted roster, a pass bound, the task budget, the wall-clock budget or a
    stop. The cleanup return reads `balance-after`, the night is decided, then the report is
    written, delivered and pruned (`1956-2079`, `5601-5646`).

✅ Observed: in all six runs the first task starts **84–93 s** after `run_started`; each gap
between a task ending and the next starting is **22.9–31.6 s** (see §4.2). This is the real shape
of a night, not a straight arrow chain.

### 1.2 Run-level `stateDiagram-v2`

```mermaid
stateDiagram-v2
    [*] --> Lock
    state "Preflight: acquire run.lock (cli.py:124-140)" as Lock
    state "Hygiene: connect, wake, keyguard, portrait, stay-on (engine.py:1136)" as Hygiene
    state "Warm start: FirstActivity + 10 s settle (device.py:292-302)" as Warm
    state "Start normalisation: known-good coins page (engine.py:5551-5598)" as Normalise
    state "Day-boundary refresh, first run of local day (#178) (engine.py:5405-5501)" as DayRefresh
    state "Cold start: only when the reload is unproved (device.py:307-320)" as ColdStart
    state "Balance before: shortcut return + read (engine.py:5234-5284)" as BalanceBefore
    state "Route: shortcut deep link (discovery.py:3244-3248)" as Route
    state "Widget: additive link fire, once per run (#205) (engine.py:1074-1107)" as Widget
    state "Open boost sheet: Earn more / Coins boost (discovery.py:2158-2447)" as OpenBoost
    state "Roster read: samples + union growth + sample bound (engine.py:1397-1587)" as RosterRead
    state "Reconcile from sheet: claimed badge raises count (#193) (engine.py:4652-4748)" as Reconcile
    state "Settled split: attributed / all-refused owner (#191/#199) (discovery.py:579-680)" as Split
    state "Select next row: cost order + daily limits (engine.py:5184-5214)" as Select
    state "Daily sign-ins: streak Collect + boost row, one dispatch (engine.py:3688-3750)" as Signin
    state "DispatchGate: resolve, audit, seal authorization (dispatch.py:130-173)" as Gate
    state "Executor + task budget (engine.py:2732-2799, 2802-2847)" as Executor
    state "Verify + record outcome (engine.py:1684-1711)" as Verify
    state "Roster diff / re-observe after a real attempt (engine.py:1729-1743)" as Diff
    state "Surface restart: shortcut + fresh read (engine.py:4117-4159)" as SurfaceRestart
    state "Coverage sample: union not yet proved (engine.py:1502-1547)" as Coverage
    state "Reset to known-good (#168) (engine.py:3203-3342)" as Reset
    state "Fresh-row retry: once, from a new observation (engine.py:3381-3501)" as Retry
    state "Blacklist: skip row until next local day (engine.py:4209-4249)" as Blacklist
    state "Row terminal: blocked / settled / daily limit (engine.py:1753-1806)" as RowTerminal
    state "Dormancy settlement: not_offered, extra probe due (engine.py:4951-5109)" as Dormancy
    state "Budget stop: wall clock, task cap or pass cap (engine.py:1397-1412, 1548-1562)" as Budget
    state "Return to coins page + balance after (engine.py:5601-5646)" as Finish
    state "Night decision: exhausted or open (engine.py:4471-4521)" as Night
    state "Report: summary.md, run.json, run.jsonl (engine.py:2042-2079)" as Report
    state "Notify + prune + release lock (engine.py:2073-2077)" as Deliver
    state "Abort: RunAborted, safety guard disarmed (engine.py:1916-1931)" as Abort
    state "Run failure: FAILED, named code (engine.py:1941-1955)" as Failed

    [*] --> Lock
    Lock --> Hygiene : lock acquired
    Hygiene --> Warm : hygiene pass
    Warm --> Normalise : app settled
    Normalise --> DayRefresh : first run of day, pre-reset frame known-good
    Normalise --> BalanceBefore : not the first run of day
    Normalise --> BalanceBefore : dirty start; reload skipped (#210)
    DayRefresh --> ColdStart : reload unproved
    ColdStart --> DayRefresh : re-enter and prove
    DayRefresh --> BalanceBefore : reload proved
    DayRefresh --> Failed : unproved after cold start
    Normalise --> Abort : reset cannot reach coins page
    BalanceBefore --> Route : coin page proven, or a balance note recorded
    Route --> Widget : first shortcut only
    Widget --> OpenBoost : landed on AdcActivity
    Widget --> Route : fire failed, fall back to shortcut (engine.py:1105-1107)
    Route --> OpenBoost : Earn more / Coins boost
    OpenBoost --> Route : empty_boost, one warm re-entry (discovery.py:3252-3262)
    OpenBoost --> RosterRead : rows present or honest empty
    RosterRead --> Reconcile
    Reconcile --> Reconcile : live action withdraws settlement (#195) (engine.py:4751-4800)
    Reconcile --> Split
    Split --> Select
    Select --> Gate : eligible row
    Select --> Signin : sign_in row first by cost (engine.py:841-849)
    Signin --> Gate : authorise the same row, then claim both keys
    Gate --> Executor : allowed + sealed token
    Gate --> RowTerminal : policy refused (normally pre-filtered)
    Executor --> Verify : executor result
    Verify --> Reset : retryable failure (#168)
    Reset --> Retry : fresh row still claimable
    Reset --> RowTerminal : row claimed/gone
    Reset --> Abort : reset still_failed (engine.py:3408-3431)
    Retry --> Verify : retried result
    Verify --> Blacklist : attempts reached AECOINS_MAX_TASK_ATTEMPTS
    Verify --> RowTerminal : no tap, non-retryable, daily limit
    Verify --> Diff : final outcome recorded
    Diff --> Select : next row or next pass
    Diff --> SurfaceRestart : surface lost or incomplete
    SurfaceRestart --> Route : shortcut re-entry
    Select --> Coverage : no row, union not proved
    Coverage --> Route : fresh sample
    Select --> Dormancy : unseen family crossed dormancy threshold
    Dormancy --> Night : not_offered recorded, night may close
    Select --> Night : no row, union proved
    Select --> Budget : elapsed, task or pass bound
    Blacklist --> Select : rest of roster continues
    RowTerminal --> Select : rest of roster continues
    Budget --> Finish : walk stopped cleanly
    Finish --> Night : completed/budget walk
    Finish --> Report : aborted, failed or stopped
    Abort --> Finish : cleanup return
    Failed --> Finish : cleanup return
    Night --> Report
    Report --> Deliver
    Deliver --> [*]
```

**What the diagram deliberately makes visible.**

- The **first navigation** is not a single arrow. `balance-before` may fire the shortcut itself
  (`runner/engine.py:5250-5263`), then discovery fires the shortcut again and the widget visit
  (`tasks/discovery.py:3244-3248`). The widget is additive, not a fallback; a failed widget fire
  returns to the shortcut route and never aborts the night (`runner/engine.py:1105-1107`).
- The **day-boundary reload has a path-only skip.** The guard tests the pre-normalisation frame;
  a dirty start that `_normalise_start()` resets goes straight to `balance-before` without the #178
  proof. The diagram draws both edges; §3.3 item 6 and follow-up
  [#210](https://github.com/alexmi256/aliexpress-coins/issues/210) record it.
- The **sheet can be empty** and that is a load fault, not an empty day. Discovery fires exactly one
  warm re-entry (`tasks/discovery.py:3252-3262`); the engine also has an empty-day contradiction
  path that forces a second read when an all-claimed frame contradicts an empty day state
  (`runner/engine.py:1200-1238`).
- **Claimed-row reconciliation and settled splits happen before selection**, not after a failure.
  A claimed badge can raise the stored count to the catalogue bound (`runner/engine.py:4652-4748`);
  a live action in any sample withdraws that raise (`4751-4800`). An unrecovered split settles when
  its attributed owner is already settled, or when every candidate owner is refused (#191/#199)
  (`tasks/discovery.py:579-680`, applied at `931-944`).
- **Recovery is not one path.** A task failure may reset to the known-good page and retry once
  (`runner/engine.py:1617-1639`, `3171-3501`); a surface loss restarts the route
  (`4117-4159`); a blacklist skips the row for the night (`4209-4249`); an abort goes straight to
  the report (`1916-1931`). The reset itself is bounded at three shortcut entries
  (`RESET_ATTEMPTS = UNEXPECTED_SCREEN_LIMIT` at `661-675`).
- **Dormancy is a night decision, not a hidden skip.** A family unseen in every trustworthy read for
  `AECOINS_FAMILY_DORMANCY_DAYS` (default 7, floor 3) is `not_offered`, recorded with its streak and
  samples, and stops blocking completion; a dormant family still gets an explicit extra probe every
  `AECOINS_FAMILY_RETRY_DAYS` (`runner/engine.py:4951-5109`, `4933-4948`,
  `tasks/families.py:31-53`).
- **Status is not the night.** The `completed` status can coexist with `Night: open` (see §4);
  the report must be read with its `Night:` line.

**Citations for the run-level states not already in the diagram.** `DispatchGate` re-runs the
catalogue decision and mints the sealed token (`tasks/dispatch.py:130-173`); the gate is installed
once per run and reused (`runner/engine.py:3126-3132`). The task budget is derived from the
catalogue (`runner/engine.py:311-336`) and enforced through the task's clock/sleep/capture seams
(`2802-2847`). A stop signal ends the walk between tasks with `RunStatus.STOPPED`
(`runner/engine.py:1397-1401`).

## 2. One machine per task family

All executors receive an authorised row from the gate (`tasks/dispatch.py:195-209`) and are selected
by `_dispatch_entry()` (`runner/engine.py:2732-2799`). `DISPATCH_TABLE` names the implementations
(`runner/engine.py:643-658`). The machines below use the executor's own verification names so an
operator can match them to `summary.md`. A state label carries the function and line range that
implements it; an edge without its own citation stays inside the source state's cited range.

### 2.1 `daily_checkin` and `boost_checkin` (two independent claims, one dispatch)

The two sign-ins are independent but `_run_signin()` calls `claim_daily_signins()`, which claims
the streak `Collect` and then the boost `Daily check-in` in one dispatch
(`runner/engine.py:3688-3750`, `tasks/signin.py:811-946`). Neither proves the other, and an
unverified claim is not recorded (`tasks/signin.py:619-630`, `797-808`). They are drawn as two
machines because either key can be the one that is already done, absent or unverified.

**`daily_checkin` (streak `Collect`)**

```mermaid
stateDiagram-v2
    state "State checked before capture (signin.py:461-462)" as Idle
    state "Wait for coin page and Collect control (signin.py:468-525)" as WaitCoin
    state "Tap Collect once + popup sweep (signin.py:534-548)" as Tap
    state "Verify: control gone / card claimed / balance delta (signin.py:568-617)" as Verify
    state "Completed, recorded (signin.py:593-617)" as Done
    state "Unverified: not recorded, task_unverified (signin.py:619-630)" as Unverified
    state "Interstitial: redeem overlay, claim already paid (signin.py:549-566)" as Redeem
    state "Already done today: no capture, no tap (signin.py:461-462)" as Already
    [*] --> Idle
    Idle --> Already : done_today
    Idle --> WaitCoin : key open
    WaitCoin --> Tap : Collect found
    WaitCoin --> Unverified : not_found / not_settled
    Tap --> Verify : sweep clear
    Tap --> Redeem : overlay followed
    Verify --> Done : positive proof
    Verify --> Unverified : no fresh proof
    Done --> [*]
    Unverified --> [*] : engine retry/blacklist policy
    Redeem --> [*]
    Already --> [*]
```

**`boost_checkin` (boost `Daily check-in` row)**

```mermaid
stateDiagram-v2
    state "State checked before capture (signin.py:659-660)" as Idle
    state "Open boost sheet and find the row's own GO (signin.py:666-700)" as Open
    state "Tap GO once + popup sweep (signin.py:709-723)" as Tap
    state "Verify: absent boost row / balance delta (signin.py:741-795)" as Verify
    state "Completed, recorded (signin.py:771-795)" as Done
    state "Unverified: not recorded, task_unverified (signin.py:797-808)" as Unverified
    state "Interstitial: redeem overlay, claim already paid (signin.py:724-739)" as Redeem
    state "Empty boost sheet: load fault, not an empty day (signin.py:905-917)" as Empty
    state "Already done today: no capture, no tap (signin.py:659-660)" as Already
    [*] --> Idle
    Idle --> Already : done_today
    Idle --> Open : key open
    Open --> Tap : row + own GO found
    Open --> Empty : sheet empty
    Open --> Unverified : row/action absent
    Tap --> Verify : sweep clear
    Tap --> Redeem : overlay followed
    Verify --> Done : positive proof
    Verify --> Unverified : no fresh proof
    Done --> [*]
    Unverified --> [*] : engine retry/blacklist policy
    Redeem --> [*]
    Empty --> [*] : task_unverified, no claim
    Already --> [*]
```

⬜ The `daily_checkin` row does not appear as a separate task record in the selected runs: the
combined dispatch reports `boost_checkin` with `daily_checkin` in its detail (for example run
`20261202T100653Z` task 1, `absent_boost_row,absent_control`). The streak claim's own evidence is
inside that detail, not a second row.

### 2.2 `coins_quiz`

One question per visit; two or four options are both measured, so the executor never assumes a
count (`tasks/quiz.py:1-30`, `675-713`). A wrong answer still pays; the result page is the primary
proof and the row is the second signal (`tasks/quiz.py:1084-1125`). The measured return route takes
15.0–15.7 s (runs `20261202T100653Z`, `20261201T100728Z`).

```mermaid
stateDiagram-v2
    state "Daily limit checked before capture (quiz.py:455-468)" as Idle
    state "Capture, settle surface, resolve row (quiz.py:490-573)" as Settle
    state "Tap row GO (quiz.py:611-617)" as Open
    state "Question page: wait for Coins quiz marker (quiz.py:618-674)" as Question
    state "Enumerate 2/4 OCR options (quiz.py:675-713)" as Options
    state "Choose banked or random answer (quiz.py:714-735)" as Answer
    state "Result page: Correct answer / Your answer / payout (quiz.py:736-820)" as Result
    state "Tap Go back (quiz.py:821-866)" as GoBack
    state "Exit: redeem overlay or coin page or next question (quiz.py:867-934)" as Exit
    state "Return via shortcut route (quiz.py:936-976)" as Return
    state "Verify row or result page (quiz.py:1034-1125)" as Verify
    state "Completed: row_gone / result_page / result_reward / interstitial (quiz.py:978-1032, 1084-1125)" as Done
    state "Skipped: daily_limit / row_vanished / row_complete; no action billed (quiz.py:455-468, 557-573)" as Skipped
    state "Failed exit: question_not_arrived / options_not_found / result_not_arrived / go_back_not_found / exit_not_reached / return_failed (quiz.py:642-674, 681-713, 756-788, 827-859, 891-923, 952-976)" as Failed
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Settle : under limit
    Settle --> Skipped : row_vanished / row_complete
    Settle --> Open : row + action
    Open --> Question : GO tapped
    Question --> Options : question arrived
    Question --> Failed : question_not_arrived
    Options --> Answer : at least 2 options
    Options --> Failed : options_not_found
    Answer --> Result : answer submitted
    Result --> Failed : result_not_arrived
    Result --> GoBack : result read
    GoBack --> Failed : go_back_not_found
    GoBack --> Exit : exit reached
    Exit --> Failed : exit_not_reached
    Exit --> Return : redeem / coin page / next question
    Return --> Failed : return_failed
    Return --> Verify : coins page proved
    Verify --> Done : positive proof
    Verify --> Failed : no observation
    Done --> [*]
    Skipped --> [*] : row still claimable / already accounted for
    Failed --> [*] : task_unverified or terminal verification
```

### 2.3 `sponsored_items` (repeatable, six rounds)

`browse_wait` with `wait_seconds: 15` and `max_per_run: 6` (`specs/tasks.yaml:89-100`). The timer
chip is the contract, not a fixed sleep: the executor polls the right-edge chip and proceeds when
the digits disappear (`tasks/browse.py:1-35`, `659-767`). Every poll also re-confirms the task
destination. Three consecutive frames on a positively named foreign surface (the home feed, coin
page, boost list or another task page) end the wait with `surface_lost` and keep the frame that
proved it (`tasks/browse.py:770-875`, `1030-1060`); the executor still returns through the shortcut
route, so the run is not aborted (`tasks/browse.py:1746-1778`). A round completes only when the row
badge advances or the row disappears from a trusted populated list (`tasks/browse.py:1885-1976`,
`2571-2668`).

```mermaid
stateDiagram-v2
    state "Daily limit checked before capture (browse.py:1297-1306)" as Idle
    state "Settle surface + resolve current row (browse.py:1325-1492)" as Find
    state "Tap GO, re-check up to MAX_PRESSES (browse.py:1505-1586)" as Open
    state "Wait for destination (browse.py:1560-1585)" as Arrival
    state "Wait timer chip until digits disappear (browse.py:1602-1621)" as Chip
    state "Each chip poll re-proves the task destination (browse.py:770-875)" as Surface
    state "Surface lost: 3 foreign frames; expected and observed named (browse.py:1746-1778, 1064-1084)" as Lost
    state "Optional Collect/Claim control (browse.py:1666-1693)" as Collect
    state "Return via shortcut route (browse.py:1705-1744)" as Return
    state "Verify badge advanced or row gone (browse.py:1885-1976)" as Verify
    state "Completed this round; repeatable if below 6 (browse.py:1950-1976)" as Done
    state "Skipped: daily_limit / row_vanished / row_complete; no action billed (browse.py:1297-1306, 1476-1493)" as Skipped
    state "Failed: surface_lost / progress_unchanged / chip_not_cleared / return_failed / foreground_lost (browse.py:1746-1778, 1823-1858, 1938-1947, 2485-2500, 2620-2647)" as Failed
    state "Surface incomplete: page never rendered, no attempt billed (browse.py:1784-1821)" as Incomplete
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Find : under limit
    Find --> Open : row + action
    Find --> Skipped : row_vanished / row_complete
    Open --> Arrival : GO accepted
    Arrival --> Chip : destination arrived
    Arrival --> Failed : task_surface_unavailable / foreground loss
    Chip --> Surface : every poll
    Surface --> Chip : destination still present
    Surface --> Lost : foreign surface for 3 consecutive frames
    Chip --> Collect : chip cleared and Collect present
    Chip --> Return : chip cleared, no Collect
    Chip --> Return : chip absent/timed out; verification decides
    Lost --> Return : measured route, task failed
    Collect --> Return : collect tapped
    Return --> Failed : return_failed
    Return --> Verify : coins page proved
    Verify --> Done : badge advanced / row gone
    Verify --> Failed : progress_unchanged
    Done --> Find : another round below max_per_run
    Done --> [*]
    Skipped --> [*] : row still claimable / already accounted for
    Failed --> [*] : task_unverified
    Incomplete --> [*] : family still claimable, night stays open (#202)
```

✅ Measured: six completed sponsored rounds took **185.4 s** in `20261202T100653Z` and **200.7 s**
in `20261201T100728Z`; per-round seconds ranged **20.5–44.6 s**. `super_discounts` uses the same
machine with `max_per_run: 3` (`specs/tasks.yaml:140-161`). `learn_to_save` is also catalogued as
`browse_wait` but was not offered in any selected run; its destination and chip remain ❓
(`specs/tasks.yaml:175-195`, `docs/05-app-knowledge.md` §5b).

### 2.4 `surprise_items` (distinct products, rounds)

Two rounds, three distinct products per round; BACK from the detail page is the scoring event and
the `N/3` page counter is the only completion signal (`tasks/surprise.py:1-40`, `954-1011`). The
roster row is a different unit: it counts completed rounds (`0/2`), and a failure sentence names
which counter it measured (`tasks/surprise.py:3311-3323`). A tile that does not move the counter is
inert; a lost grid is re-entered through the shortcut/boost route, bounded
(`tasks/surprise.py:1528-2126`, `2168-2246`). The 2026-12-05 restyle prints the pill as separate
`3` and `/3` OCR boxes, so the reader joins the crop's boxes before matching
(`tasks/surprise.py:866-890`); the wrapped subtitle's `coins` continuation is not a product tile
(`tasks/surprise.py:298-307`, `3123-3134`).

A round that cannot progress now ends cheaply and names the fact that decided it:

- `grid_exhausted` — no openable tile remained after the bounded scrolls, with the tile, scroll and
  page-counter evidence in the sentence (`tasks/surprise.py:1822-1823`, `2516-2543`).
- `retreat_budget` — `MAX_RETREATS_PER_ROUND` product pages opened before the round completed
  (`tasks/surprise.py:230-237`, `1688-1697`, `2562-2572`).
- `round_budget` — the round's wall-clock bound was spent while it was still finding fresh tiles
  (`tasks/surprise.py:201-207`, `1683-1686`, `2547-2559`).

```mermaid
stateDiagram-v2
    state "Daily limit checked before capture (surprise.py:1017-1026)" as Idle
    state "Capture, settle surface, resolve row (surprise.py:1054-1148)" as Settle
    state "Tap row GO, wait for grid (surprise.py:1163-1236)" as Open
    state "Read N/3 page counter (surprise.py:1237-1262)" as Counter
    state "Round: pick an unopened distinct tile (surprise.py:1528-2126)" as Round
    state "Product detail: leave purchase controls untouched (surprise.py:1637-2135)" as Detail
    state "BACK; page counter must advance (surprise.py:1650-2133)" as Back
    state "3/3: Mission Completed overlay / Next round (surprise.py:1308-1379)" as Mission
    state "Return via shortcut route (surprise.py:1381-1396)" as Return
    state "Recheck row badge; page counter is primary proof (surprise.py:1419-1461)" as Verify
    state "Completed: counter_complete (surprise.py:1463-1487)" as Done
    state "Grid exhausted: no openable tile after bounded scrolls (surprise.py:1822-1832)" as Exhausted
    state "Retreat budget: too many product pages, round not complete (surprise.py:1688-1697)" as Retreats
    state "Round budget: time bound spent while tiles kept appearing (surprise.py:1683-1686)" as Timeout
    state "Skipped: daily_limit / row_vanished / row_complete; no action billed (surprise.py:1017-1026, 1125-1148)" as Skipped
    state "Failed exits: grid_not_arrived / counter_unreadable / next_round_not_arrived / progress_unchanged (surprise.py:1211-1262, 1349-1379, 1489-1508)" as Failed
    state "Lost grid: re-enter shortcut/boost, bounded (surprise.py:2170-2248)" as Lost
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Settle : under limit
    Settle --> Skipped : row_vanished / row_complete
    Settle --> Open : row + action
    Open --> Counter : grid arrived
    Open --> Failed : grid_not_arrived
    Counter --> Round : counter readable
    Counter --> Failed : counter_unreadable
    Round --> Detail : tile tapped
    Round --> Lost : grid/card surface lost
    Round --> Exhausted : no unopened tile after scrolls
    Round --> Timeout : round budget spent
    Detail --> Back : BACK
    Detail --> Retreats : product-page cap, no credit
    Back --> Round : counter advanced, round not complete
    Back --> Mission : counter reached 3/3
    Back --> Failed : progress_unchanged
    Mission --> Round : Next round shown
    Mission --> Return : final round
    Lost --> Open : re-entered grid
    Return --> Verify : coins page proved
    Verify --> Done : counter/row agreed
    Verify --> Failed : progress_unchanged
    Done --> Open : another round below max_per_run
    Done --> [*]
    Skipped --> [*] : row still claimable / already accounted for
    Exhausted --> [*] : task_unverified / blacklist after attempts
    Retreats --> [*] : task_unverified / blacklist after attempts
    Timeout --> [*] : task_unverified / blacklist after attempts
    Failed --> [*] : task_unverified / blacklist after attempts
```

✅ Measured: completed rounds took **133.6–153.7 s**; stale-row `row_vanished` skips took **2.1–2.5 s**
(see §4.3). The long duration is the three details, BACKs, counter re-reads and one lost-grid
re-entry; it is not a single dwell.

### 2.5 `search_for_what_you_love` (two submitted searches)

Each round opens the landing, focuses the field, types a benign query, submits it, and counts the
round only when the results surface shows the query and a product price; landing alone is never a
search (`tasks/search.py:1-31`, `392-1126`). The row badge is the counter: `0/2 → 1/2`, and the row
is gone at `2/2`.

The badge is read before the round when it is available. A row that disappears **after our search**
from a trusted populated boost list is completion (`row_gone`), even when the entry counter was
unreadable or the last readable counter was not yet at `N/N`: the subject of a progress comparison
no longer exists, so there is nothing to compare. A row that disappears **before this visit acted**
is the withdrawn/stale-roster case (`row_vanished`) and is never booked as completion (#181/#199).
If the row is absent but the frame does not prove a populated sheet, the result is the named surface
failure `no_observation`, not `progress_unchanged`. A missing counter is never rendered as `?/?`:
with the row still present it is `counter_unreadable` or `no_change` with the expected value and
`unreadable` as the observation (#234).

```mermaid
stateDiagram-v2
    state "Daily limit and badge checked (search.py:419-566)" as Idle
    state "Capture, settle surface, resolve row (search.py:463-547)" as Settle
    state "Open landing from row GO (search.py:626-644)" as Landing
    state "Find search field (search.py:709-739)" as Field
    state "Type query, submit with IME enter (search.py:741-779)" as Submit
    state "Wait for results surface: query + product price (search.py:765-842)" as Results
    state "Return via shortcut route (search.py:845-881)" as Return
    state "Re-open boost list and await badge (search.py:883-909)" as Badge
    state "Badge advanced: record round (search.py:911-940)" as Advanced
    state "Row gone after our action: completed / row_gone (search.py:942-969)" as Gone
    state "Completed: row_gone or a readable N/N badge (search.py:911-940, 1064-1126)" as Done
    state "Skipped: daily_limit / row_vanished / row_complete; no action billed (search.py:432-442, 538-562)" as Skipped
    state "Failed exits: landing_not_arrived / search_field_not_found / results_not_reached / progress_unchanged / no_change / counter_unreadable / no_observation / return_failed (search.py:678-739, 813-842, 1006-1063, 1082-1099)" as Failed
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Settle : round remains
    Settle --> Skipped : row_vanished / row_complete
    Settle --> Landing : row + action
    Landing --> Field : landing arrived
    Landing --> Failed : landing_not_arrived
    Field --> Submit : field found
    Field --> Failed : search_field_not_found
    Submit --> Results : query submitted
    Results --> Failed : results_not_reached
    Results --> Return : results proved
    Return --> Failed : return_failed
    Return --> Badge : coins page proved
    Badge --> Advanced : badge advanced
    Badge --> Gone : row absent on a populated sheet
    Badge --> Failed : progress_unchanged / no_change / counter_unreadable
    Badge --> Failed : row absent, sheet not provable (no_observation)
    Advanced --> Landing : another round
    Advanced --> Done : badge complete
    Gone --> Done
    Done --> [*]
    Skipped --> [*] : row still claimable / already accounted for
    Failed --> [*] : task_unverified
```

✅ Measured: three completed visits took **55.1–57.9 s** (two rounds each); the return route alone
was **19.4–21.4 s** per visit (runs `20261201T100728Z`, `20261202T100653Z`, `20261203T101629Z`).

### 2.6 `super_discounts`

A three-round `browse_wait` with `wait_seconds: 15`, `repeatable: true`,
`max_per_run: 3` (`specs/tasks.yaml:140-161`). It is the §2.3 machine, but its own
row badge is the round counter: a completed round must advance `0/3 → 1/3 → 2/3`, and the
final round may instead remove the row. A cleared 15 s chip whose badge did not advance is
`progress_unchanged`, not a completion (#221). The §2.3 surface check also applies: a home feed or
another known foreign page for three consecutive polls ends the round as `surface_lost` rather than
waiting out the 15 s chip (`tasks/browse.py:770-875`, `1746-1778`).

```mermaid
stateDiagram-v2
    state "Daily limit checked (browse.py:1297-1306)" as Idle
    state "Resolve row, tap GO (browse.py:1325-1586)" as Open
    state "Wait 15 s chip; optional Collect (browse.py:1602-1693)" as Chip
    state "Each chip poll re-proves the task destination (browse.py:770-875)" as Surface
    state "Surface lost: 3 foreign frames; expected and observed named (browse.py:1746-1778)" as Lost
    state "Return via shortcut (browse.py:1705-1744)" as Return
    state "Verify badge advanced or row gone (browse.py:1885-1976)" as Verify
    state "One re-entry when the first read is unchanged (browse.py:2485-2500)" as Refresh
    state "Completed this round: badge advanced / row_gone / row_claimed (browse.py:1950-1976)" as Done
    state "Skipped: daily_limit / row_vanished / row_complete; no action billed (browse.py:1297-1306, 1476-1493)" as Skipped
    state "Failed: surface_lost / progress_unchanged / no_change / return_failed (browse.py:1746-1778, 2620-2647)" as Failed
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Open : under 3 rounds
    Open --> Skipped : row_vanished / row_complete
    Open --> Chip : destination arrived
    Chip --> Surface : every poll
    Surface --> Chip : destination still present
    Surface --> Lost : foreign surface for 3 consecutive frames
    Chip --> Return : chip cleared or absent
    Lost --> Return : measured route, task failed
    Return --> Verify : coins page proved
    Verify --> Done : badge advanced / row gone / row claimed
    Verify --> Refresh : unchanged on a trusted sheet
    Refresh --> Verify
    Verify --> Failed : still unchanged
    Done --> Open : another round below 3
    Done --> [*]
    Skipped --> [*]
    Failed --> [*]
```

✅ Two completed visits took **41.6 s** and **42.8 s** (runs `20261203T101629Z`,
`20261202T100653Z`). The 2026-12-04 `0/3` capture is
`tests/data/flows/earn_more_coins_issue_220_sheet_top.png`; the round-count update is #221.

### 2.7 `shopping_credits_checkin`

A `browse_wait` row (`wait_seconds: 15`) whose destination is the invite-only `World Tour Go` event,
not a shopping-credit page. The landing is identified structurally; a claimed row after the visit
settles the task as `row_claimed` even if the first result was unverified (#198,
`docs/05-app-knowledge.md` §5). The executor is still the browse machine (§2.3); the difference is
the claimed-row settlement and the failure exits `unexpected_screen`/`no_change`.

```mermaid
stateDiagram-v2
    state "Daily limit checked (browse.py:1077-1088)" as Idle
    state "Capture, settle surface, resolve row (browse.py:1107-1274)" as Find
    state "Open row GO; wait for invite-only event landing (browse.py:1287-1367)" as Event
    state "Wait dwell / countdown; return via shortcut (browse.py:1369-1523)" as Return
    state "Verify row: claimed badge or live GO (browse.py:1625-1689)" as Verify
    state "Completed: row_gone / row_claimed (browse.py:1690-1716; engine.py:1684-1701)" as Done
    state "Skipped: daily_limit / row_vanished / row_complete; no action billed (browse.py:1077-1088, 1256-1274)" as Skipped
    state "Failed: no_change / unexpected_screen / progress_unchanged (browse.py:1718-1741)" as Failed
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Find : under limit
    Find --> Skipped : row_vanished / row_complete
    Find --> Event : row + action
    Event --> Return : landing reached or dwell bound
    Return --> Verify : coins page proved
    Verify --> Done : row claimed or gone
    Verify --> Failed : row still offers live GO
    Done --> [*]
    Skipped --> [*]
    Failed --> [*] : task_unverified, claimable next run
```

✅ Measured: **69.7–157.5 s** across four dispatches; the one completion took **128.4 s** and ended
`row_gone` (`20261203T123115Z`). The three failures were `unexpected_screen` or `no_change`. This
family is the largest single-task variance in the sample.

### 2.8 `recently_viewed`

A one-round `browse_wait` with `wait_seconds: 20`, but the decisive evidence is a **cleared dwell
chip plus the row disappearing**; a missing row with an uncleared chip is rotation, not completion
(`specs/tasks.yaml:183-204`, `tasks/browse.py:1938-1947`). The destination is also re-proved on every
chip poll: the recorded `Recently viewed` list (frame 007) followed by the home feed (frame 009) is
`surface_lost`, not a wait to the 20 s bound (`tasks/browse.py:770-875`, `1030-1084`, `1746-1778`).

```mermaid
stateDiagram-v2
    state "Daily limit checked (browse.py:1297-1306)" as Idle
    state "Resolve row, tap GO (browse.py:1325-1586)" as Open
    state "Wait 20 s chip (browse.py:1602-1621)" as Chip
    state "Each poll proves the Recently viewed list (browse.py:770-875)" as Surface
    state "Surface lost: home feed/foreign page for 3 frames (browse.py:1746-1778, 1064-1084)" as Lost
    state "Return via shortcut (browse.py:1705-1744)" as Return
    state "Verify row + chip state (browse.py:1885-1976)" as Verify
    state "One re-entry when the first read is unchanged (browse.py:2485-2500)" as Refresh
    state "Completed: row_gone and chip cleared (browse.py:1950-1976)" as Done
    state "Skipped: daily_limit / row_vanished / row_complete; no action billed (browse.py:1297-1306, 1476-1493)" as Skipped
    state "Chip not cleared: rotation, not completion (browse.py:1938-1947)" as Rotated
    state "Failed: surface_lost / no_change / no_observation / return_failed (browse.py:1746-1778, 2620-2647)" as Failed
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Open : under limit
    Open --> Skipped : row_vanished / row_complete
    Open --> Chip : Recently viewed page
    Chip --> Surface : every poll
    Surface --> Chip : destination still present
    Surface --> Lost : foreign surface for 3 consecutive frames
    Chip --> Return : chip cleared or absent
    Lost --> Return : measured route, task failed
    Return --> Verify : coins page proved
    Verify --> Done : row gone and chip cleared
    Verify --> Rotated : row gone, chip not cleared
    Verify --> Refresh : unchanged on a trusted sheet
    Refresh --> Verify
    Verify --> Failed : still unchanged
    Done --> [*]
    Skipped --> [*] : row still claimable / already accounted for
    Rotated --> [*]
    Failed --> [*]
```

✅ Measured: **40.8 s** (`20261202T100653Z`) and **123.5 s** (`20261203T101629Z`, which included a
recovery); both completed as `row_gone`. The 20 s value is a poll bound, not a fixed sleep.

### 2.9 `coins_shortcut_visit` (create → launch → verify → remove)

`GO` opens Android's `Create shortcut` sheet, not the coin page. The executor accepts the explicit
`Create shortcut` control, confirms `Add to home screen`, launches the created item's own persisted
intent, polls the trusted coin page for a readable +1, and removes the item it created
(`tasks/shortcut.py:1-35`, `246-662`, `665-965`). A launcher frame after the dispatch is foreground
loss, never completion (`tasks/shortcut.py:903-938`).

```mermaid
stateDiagram-v2
    state "Daily limit + balance before from trusted coin page (shortcut.py:279-301, 411-463)" as Idle
    state "Find row on scrolled boost list; one route restart if absent and unconfirmed (shortcut.py:303-409)" as Find
    state "Re-resolve on settled frame (shortcut.py:465-490)" as Settled
    state "Tap row GO; wait for shortcut sheet (shortcut.py:492-494)" as GO
    state "Create shortcut -> Add to home screen (shortcut.py:720-797)" as Create
    state "Launch created/reused shortcut intent (shortcut.py:799-841)" as Launch
    state "Wait for coin page; one reload if needed (shortcut.py:843-901)" as Return
    state "Verify readable +1 (shortcut.py:870-901, 520-560)" as Verify
    state "No sheet: return to coin page and read balance (shortcut.py:604-618)" as NoSheet
    state "Completed: balance_delta; remove a created shortcut if any (shortcut.py:517, 520-560, 618-635)" as Done
    state "Skipped: daily_limit / row_vanished; no action billed (shortcut.py:281-292, 382-398)" as Skipped
    state "Failed exits: balance_unreadable_before / row_not_settled / shortcut_sheet_absent / shortcut_sheet_no_create / shortcut_creation_uncertain / shortcut_launch_failed / launcher_shortcut_not_found / foreground_lost_after_action / return_to_coins_page_failed / balance_unreadable_after (shortcut.py:436-451, 476-490, 604-661, 720-841, 903-954)" as Failed
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Find : under limit
    Find --> Settled : row found
    Find --> Skipped : row_vanished
    Find --> Failed : surface failure
    Settled --> GO : action settled
    Settled --> Failed : row_not_settled
    GO --> Create : sheet appeared
    GO --> NoSheet : no sheet appeared
    NoSheet --> Done : bright +1 (balance_delta)
    NoSheet --> Failed : balance_unreadable_after
    NoSheet --> Failed : shortcut_sheet_absent
    Create --> Launch : pin created/reused/confirmed
    Create --> Failed : shortcut_sheet_no_create / creation_uncertain
    Launch --> Return : intent fired or home tap
    Launch --> Failed : shortcut_launch_failed / launcher_shortcut_not_found
    Return --> Verify : coin page proved
    Return --> Failed : foreground_lost_after_action / return_to_coins_page_failed
    Verify --> Done : bright +1
    Verify --> Failed : balance_unreadable_after / shortcut_sheet_no_credit
    Done --> [*]
    Skipped --> [*] : row still claimable / already accounted for
    Failed --> [*] : task_unverified; cleanup still runs
```

✅ Measured: three completions took **53.2–63.0 s**; all recorded `balance_delta`. The cleanup is
package-wide (`cmd shortcut clear-shortcuts`) because Android exposes no per-pin adb delete
(`tasks/shortcut.py:1-35`; `docs/05-app-knowledge.md` §5).

### 2.10 `notifications`

The row has measured destinations for immediate credit (no dialog), the app pre-prompt, the Android
runtime dialog, an OS settings redirect, and - on the 2026-12-04 restyled prompt - a documented adb
grant followed by a forced re-entry (`tasks/notifications.py`). `Allow` is the intended control when
the runtime dialog exists; a denial is a recorded terminal outcome, not a crash. An OS settings
redirect is `routed_to_settings` and stops without flipping the switch.

The restyled `Don't miss out on coins` / `Enable push notifications to collect your coins daily`
pre-prompt has no measurable grant control: its CTA is clipped and opens app-info settings, and the
real `Enable all notifications` node has zero bounds. The executor therefore calls
`adb shell pm grant com.alibaba.aliexpresshd android.permission.POST_NOTIFICATIONS` only for that
dead end (and only when the probe still reads denied), then fires the shortcut again and requires
the row to be gone or claimed on the fresh boost read. A grant we attempted - through the dialog or
adb - is complete only when the row proves it; the dialog closing and the probe are supporting
evidence. Without a grant attempt the probe keeps its historical completion role. A failed grant is
the named `notification_grant_unavailable`; the attempt is refunded and the row is blocked for this
run, not blacklisted.

```mermaid
stateDiagram-v2
    state "Daily limit + permission probe before capture" as Idle
    state "Classify entry screen" as Classify
    state "Row GO; no dialog -> immediate credit" as Tap
    state "App pre-prompt: old Enable all, or restyled dead end" as AppPrompt
    state "System dialog: Allow or Don't allow" as Dialog
    state "adb pm grant POST_NOTIFICATIONS" as Grant
    state "Forced shortcut re-entry; read the row again" as Reenter
    state "OS settings: stop without toggling" as Settings
    state "Verify row / permission probe" as Verify
    state "Completed: row evidence after re-entry" as Done
    state "Skipped: daily_limit; no capture, no dialog" as Skipped
    state "Terminal: permission_denied / routed_to_settings" as Terminal
    state "Failed: notification_grant_unavailable / grant_not_observed / no_change" as Failed
    [*] --> Idle
    Idle --> Skipped : daily_limit
    Idle --> Classify : under limit
    Classify --> Settings : already on OS settings
    Classify --> AppPrompt : pre-prompt already visible
    Classify --> Dialog : system dialog already visible
    Classify --> Tap : task surface
    Tap --> AppPrompt : restyled pre-prompt
    Tap --> Dialog : runtime dialog
    Tap --> Settings : settings redirect
    Tap --> Verify : no dialog / direct credit
    AppPrompt --> Dialog : legacy Enable all tapped
    AppPrompt --> Grant : restyled prompt has no measured control
    AppPrompt --> Terminal : deny
    Dialog --> Verify : Allow tapped and confirmed
    Dialog --> Terminal : denied / grant did not take
    Grant --> Reenter : probe reads granted
    Grant --> Failed : pm grant failed / probe still denied
    Reenter --> Done : row gone or claimed
    Reenter --> Failed : row still present
    Settings --> Terminal : routed_to_settings
    Verify --> Done : row proves it, or probe when no grant was attempted
    Verify --> Failed : grant_not_observed / no change
    Done --> [*]
    Skipped --> [*] : daily limit, row untouched
    Terminal --> [*] : terminal, recorded
    Failed --> [*] : named cause, no blind retry
```

✅ The restyled dead end is measured: run `20261205T015450Z` showed no runtime dialog, and the
#228 frame is `tests/data/flows/notifications_issue_228_app_prompt.png`. After the documented grant
and a fresh re-entry the row cleared and the balance moved `343 -> 348`; `dumpsys package` showed
`POST_NOTIFICATIONS: granted=true`. A failed grant is `notification_grant_unavailable` and is not
billed to the family (see §3.1).

### 2.11 `coins_widget` (synthesised visit; the row has no executor)

The row `Add & start using our widget` is still catalogued with `category: widget`, which is not in
`_EXECUTORS`; the engine records it as `no executor` (`runner/engine.py:631-658`, `4331-4339`;
`specs/tasks.yaml:243-253`). Separately, the run fires the captured widget click intent **once**,
after the first shortcut and before the first roster read. It is additive: it installs no widget,
is not a fallback route, and a failure leaves the run on the shortcut route
(`runner/engine.py:1074-1107`; `tasks/discovery.py:3241-3248`; `tasks/surface.py:243-282`;
`runner/device.py:345-379`).

```mermaid
stateDiagram-v2
    state "First shortcut fired (discovery.py:3244-3248)" as FirstShortcut
    state "Once-per-run flag set before the fire (engine.py:1083-1086)" as Once
    state "Fire synthesised widget deep link (surface.py:243-282; device.py:345-365)" as Fire
    state "Landed on AdcActivity (device.py:366-379)" as Landed
    state "Fallback: stay on shortcut route, never abort (engine.py:1105-1107)" as Fallback
    state "Read the following roster (engine.py:1193-1198)" as Read
    state "Row seen: category widget has no executor (engine.py:4331-4339)" as Row
    state "Row terminal: no executor, reported skipped (engine.py:4331-4339)" as Terminal
    [*] --> FirstShortcut
    FirstShortcut --> Once : first shortcut fire
    Once --> Fire : flag was false
    Fire --> Landed : AdcActivity
    Fire --> Fallback : fire failed / not AdcActivity
    Landed --> Read
    Fallback --> Read
    Read --> [*] : visit is evidence only
    [*] --> Row
    Row --> Terminal : no executor
    Terminal --> [*]
```

❓ Whether the visit ever credits the row is still unresolved; the live evidence is a single
post-fire read with no pre-fire baseline (`docs/05-app-knowledge.md` §8). The visit is therefore
drawn as evidence, not as a completion path.

### 2.12 Refused families (terminal states, once)

Refusal is decided before an executor sees a row: the catalogue's deny rules and the default deny
(`unrecognised`) produce a stable refusal code (`tasks/dispatch.py:1-24`, `130-192`;
`specs/tasks.yaml:265-357`). These are terminal; they are drawn once here and are not repeated in
each family diagram.

```mermaid
stateDiagram-v2
    state "Observed row: title/subtitle" as Row
    state "spending_order: order / buy / checkout / purchase" as R_order
    state "spending_cart: add to cart / cart" as R_cart
    state "currency_water: water / water-to-win / convert water" as R_water
    state "currency_diamonds: diamonds / convert diamonds" as R_diamonds
    state "currency_energy: energy / convert energy" as R_energy
    state "social: share / invite / win rewards together" as R_social
    state "review: leave/write a review" as R_review
    state "game_play_and_earn: Play & Earn" as R_play
    state "game_merge_boss: Merge Boss" as R_merge
    state "game_gogo_match: GoGo Match" as R_gogo
    state "game_shelf_shuffle: Shelf Shuffle" as R_shelf
    state "game_prize_land: Prize Land" as R_prize
    state "game_other: generic game/games" as R_game
    state "unrecognised: no allow rule and no deny rule" as R_unknown
    [*] --> Row
    Row --> R_order : order/buy caption
    Row --> R_cart : cart caption
    Row --> R_water : water caption
    Row --> R_diamonds : diamonds caption
    Row --> R_energy : energy caption
    Row --> R_social : share/invite caption
    Row --> R_review : review caption
    Row --> R_play : Play & Earn
    Row --> R_merge : Merge Boss
    Row --> R_gogo : GoGo Match
    Row --> R_shelf : Shelf Shuffle
    Row --> R_prize : Prize Land
    Row --> R_game : generic game
    Row --> R_unknown : default deny
    R_order --> [*]
    R_cart --> [*]
    R_water --> [*]
    R_diamonds --> [*]
    R_energy --> [*]
    R_social --> [*]
    R_review --> [*]
    R_play --> [*]
    R_merge --> [*]
    R_gogo --> [*]
    R_shelf --> [*]
    R_prize --> [*]
    R_game --> [*]
    R_unknown --> [*]
```

The issue's four named codes (`spending_order`, `spending_cart`, `currency_water`, `social`) are
included with the other nine deny keys so the picture is complete; the last state is the
default-deny fallback. `coins_shortcut` (the `Add a coins shortcut` setup row) is a separate
terminal `no executor`, not a policy refusal (`runner/engine.py:643-658`, `4331-4339`).

### 2.13 Inferred timed visits and unknown-card capture (#220)

Two card reads can be produced before the catalogue is consulted: a row can be a tail fragment of a
wrapped title, and an unknown row can state its own dwell in plain text. Discovery resolves the first
from geometry and the second only after every deny and allow rule has missed.

```mermaid
stateDiagram-v2
    state "Read action row + adjacent action-less rows in the same raw cluster" as Card
    state "Join exact OCR text; try shortest catalogue-matchable span" as Rejoin
    state "Catalogue default deny? rule is None" as Unknown
    state "Deny rule matched: refuse, never infer" as Refused
    state "Duration in title/subtitle/card text" as Duration
    state "Spend/cart/order/redeem/share wording" as Spend
    state "Synthetic timed_visit_<label> browse_wait row" as Timed
    state "unrecognised_task + card crop + summary line" as Capture
    [*] --> Card
    Card --> Rejoin : fragment or wrapped title
    Card --> Unknown : whole label
    Rejoin --> Unknown : no catalogue phrase
    Rejoin --> Refused : deny phrase
    Rejoin --> Timed : allow phrase
    Unknown --> Refused : explicit deny rule
    Unknown --> Duration : default deny
    Duration --> Spend : duration found
    Duration --> Capture : no duration
    Spend --> Capture : deny wording present
    Spend --> Timed : clear wording
    Refused --> [*] : never dispatched
    Timed --> [*] : browse_wait executor, verified by chip/badge/row/balance
    Capture --> [*] : deny remains the action
```

The reconstruction spans one raw OCR card: the action row plus at most three action-less rows
above it, within the frame-derived row tolerance and horizontal overlap. A different task title or
another action ends it. The joined text is still matched exactly; a fragment cannot become a family
by similarity. The timed row is the only inferred allow: `wait_seconds` is the stated duration plus
a 5 s poll margin, and completion is proved by the same browse evidence as a catalogue
`browse_wait` row, never by the tap. Purchase/cart/order/checkout/redeem/share/invite/spend wording
keeps a duration card on the deny path; the catalogue deny list is checked first and is unchanged.

After those paths, a row with no key and no rule yields the `unrecognised_task` event, a crop of its
card under the run's `shots/`, and one summary line naming the unknown family. The event carries the
label fragments, subtitle, action glyph, badge and card geometry. Deny remains the default action:
nothing unknown is dispatched. A recurring unknown is closed by adding its measured contract to
`specs/tasks.yaml`, after which the exact allow pattern replaces the inference.

### 2.14 Cross-frame binding and unbound evidence (#226)

The restyled 2026-12-04 sheet has taller cards, so one frame can carry a row's title at the bottom
edge while its `GO` is only read on the next scroll sample. Binding is therefore by family, not by
frame:

```mermaid
stateDiagram-v2
    state "Enumerate frame: title row, action row, or title-without-action" as Frame
    state "Same family key on another sampled frame" as Family
    state "Attach live action to first-seen title/card copy" as Bind
    state "Every visible action owned by an entry?" as Invariant
    state "action_unbound + unbound-action crop" as Unbound
    state "action_unbound + card-unreadable crop" as Card
    [*] --> Frame
    Frame --> Family : another sample names the same key
    Family --> Bind : action frame supplies GO
    Bind --> Invariant
    Frame --> Invariant : one frame already carries both
    Invariant --> [*] : every action bound
    Invariant --> Unbound : visible GO has no row
    Invariant --> Card : title has no readable card
```

The downward scan and the restore-to-top swipes are both sampled. A title from frame *n* and its
control from frame *n+1* join on the catalogue key (or the rendered title when no key exists), keeping
the first-seen title and card copy and attaching the live action. A title-only card can also supply
the rendered title for an action frame that only caught the subtitle alias. The split guard still
withholds a control that shares an OCR box with another task title; measured card subtitles such as
`Never miss your daily check-in!` are the one exception, because they are this card's own copy.

`Roster.unbound_actions` is the explicit remainder of `visible_action_count`: every action not owned
by an entry. `Roster.unreadable_cards` holds a recognised title whose card structure never became a
row. Both carry card geometry and a frame, so the engine writes an `unbound-action-*` or
`card-unreadable-*` crop and stops with `action_unbound` when no dispatchable row remains. An allowed
row with no bindable action is the same parse failure; it never spends the two no-progress passes.

## 3. The fallback table

### 3.1 Failure codes — complete against `FailureCode`

**Completeness check.** The enum at `runner/failures.py` has **19** members and
`FAILURE_TABLE` has **19** entries. I listed the enum members with

```sh
grep -E "^    [A-Z_]+ = '" src/aliexpress_coins/runner/failures.py
```

and diffed that set against the first column below; the result was `19 matched, 0 missing, 0 extra`. The
runbook's own `tests/test_docs.py` performs the same set comparison for §10, so a renamed
or added code fails the gate even if this table is forgotten. `surface_incomplete` is in the enum
but the runbook table it is checked against is the operator's; this table adds the engine path.

`blocks the night` is used in the operator sense: **yes** means the run stops without a night
decision (no `Night:` record), **open** means the task/day stays claimable for a later run, and
**no** means the walk can end cleanly. A task failure is not a run abort unless its spec says so.

| code | what triggers it | what the run does next | blocks the night? | implementation |
|---|---|---|---|---|
| `device_offline` | adb stops answering; `DeviceUnavailable` / `SnapshotError` | stage retry ×1, then abort `RunAborted`/`FAILED`; report the code | yes — run stops, no night decision | spec `runner/failures.py:138-145`; classify `364-365`; raise `runner/device.py:227-229` |
| `device_sleeping` | screen stayed dark after `KEYCODE_WAKEUP` | stage retry ×1, then abort | yes — run stops | spec `runner/failures.py:146-153`; raise `runner/device.py:241-248` |
| `device_locked` | keyguard still showing after wake/swipe (PIN/biometric) | no retry; abort immediately; a human must unlock | yes — run stops | spec `runner/failures.py:154-161`; raise `runner/device.py:254` |
| `app_not_installed` | `pm path` reports no AliExpress package | no retry; abort immediately | yes — run stops | spec `runner/failures.py:162-169`; raise `runner/device.py:267` |
| `app_launch_failed` | `FirstActivity` did not start | stage retry ×1, then abort | yes — run stops | spec `runner/failures.py:170-177`; raise `runner/device.py:277, 301` |
| `unsupported_geometry` | frame has no measured profile/calibration | no retry; taxonomy refusal; abort | yes — run stops | spec `runner/failures.py:178-185`; classify `356-357`; **no producer in `src/`** (see §3.3) |
| `frame_undecodable` | `screencap` returned bytes that are not a decodable PNG | no retry; abort (device answered) | yes — run stops | spec `runner/failures.py:186-193`; raise `perception/capture.py:62, 68`; classify `358-359` |
| `app_logged_out` | sign-in/account prompt instead of the signed-in account | no retry; abort at first detection | yes — run stops | spec `runner/failures.py:194-201`; guard `runner/engine.py:3630-3636`; classify `346-347` |
| `navigation_failed` | route did not reach the promised screen; `StateTimeout` | route's own warm re-entry; fall back to the readable surface and report `route_error`; inside a task it becomes `task_unverified` | open if a task was lost; no run abort by itself | spec `runner/failures.py:202-209`; classify `362-363`; fallback `runner/engine.py:2686-2729`; task map `377-380` |
| `surface_incomplete` | destination page never rendered after GO; skeleton/loading only | no attempt billed (refunded), row remains claimable; night stays open (#202) | open — day is not complete | spec `runner/failures.py:210-217`; browse `tasks/browse.py:1524-1561`; refund `runner/engine.py:1660-1670`; task mapping `3757-3758` |
| `action_unbound` | a visible `GO` has no row, an allowed row has no bindable control, or a recognised title has no readable card; crops are written under `shots/` | stop with the parse failure before another idle sweep; no tap is issued (#226) | yes — no night decision; the card must be re-read | spec `runner/failures.py:218-225`; check `runner/engine.py:4149-4194`; evidence `runner/engine.py:5780-5845`; discovery `tasks/discovery.py:1132-1172` |
| `popup_unclosable` | a modal cannot be closed without guessing at a tap | no retry; abort immediately (never tap a guess) | yes — run stops | spec `runner/failures.py:226-233`; raise `control/popups.py:593`; route re-raise `runner/engine.py:2679-2683` |
| `notification_grant_unavailable` | the restyled notification prompt has no measurable grant control, and the documented adb `pm grant` failed or the probe still read denied (#228) | no retry; refund the dispatch attempt, block the row for this run and leave it claimable for a later day; never blacklist it for our tooling | open — no night decision; the row is not billed | spec `runner/failures.py`; executor `tasks/notifications.py::_finish_grant_via_adb`; mapping `runner/engine.py::_from_executor`; refund `runner/engine.py::_page_did_not_load` |
| `task_unverified` | task did not prove completion (badge/row/result/balance) | task retry ×1 only when no tap was issued; reset-and-re-read before retry; otherwise report and keep claimable | open if still claimable; blacklist if attempts exhausted | spec `runner/failures.py:226-233`; engine retry `runner/engine.py:1763-1806`; `_night_record` `4507-4519` |
| `unexpected_screen` | same unrecognised screen three times; recovery cannot reach coins page | task fails on third sighting; task-level return first, run abort only if recovery fails | yes if recovery fails; task otherwise open | spec `runner/failures.py:234-241`; guard `runner/safety.py:81, 433`; engine `runner/engine.py:3514-3587` |
| `dangerous_control` | short buy/checkout/cart/redeem caption in the task content area while a task is running; the fixed bottom-navigation band (`Home · Shop · BUY · Cart · Account`) is excluded by place (#217) | abort before tap; safety guard disarms | yes — run stops | spec `runner/failures.py:242-250`; guard `runner/safety.py:402, 603-746` |
| `balance_decreased` | readable coin balance fell below the baseline | abort: something spent coins without approval | yes — run stops | spec `runner/failures.py:251-258`; guard `runner/safety.py:443` |
| `budget_exhausted` | wall-clock, task cap or pass cap reached | stop the walk cleanly, write the bound and remaining rows; night may still be open | no — clean budget stop; open if work remains | spec `runner/failures.py:259-266`; checks `runner/engine.py:1397-1412, 1449-1453, 1548-1562`; in-task `1640-1659` |
| `internal_error` | unexpected exception at run level | no retry; abort and report the class | yes — run stops | spec `runner/failures.py:267-274`; catch `runner/engine.py:1941-1955` |

### 3.2 Recoveries — every named recovery edge

| recovery | what triggers it | what the run does next | blocks the night? | implementation |
|---|---|---|---|---|
| reset to known-good (#168) | retryable task failure; start frame not a coins page; day-boundary reload | bounded shortcut return (3 entries), require settled coins page, re-observe, retry once only if the fresh row still has a claimable action | a row-level retry failure keeps the night open; a reset that cannot reach the coins page records `still_failed` and aborts the run | `runner/engine.py:3203-3342`, trigger `3171-3189`, task retry `3381-3501`, reset abort `3408-3431`, start `5551-5598` |
| surface restart | pass finds an unknown/empty/lost/incomplete surface | fire the shortcut, re-read the best surface, record `RecoveryRecord`; one idle pass tolerated | no; open if still unreadable | `runner/engine.py:3893-3932`, `3944-3963`, `4117-4159` |
| warm re-entry | boost sheet is the documented empty load fault | fire the shortcut once more and re-read; never report an empty day | no | `tasks/discovery.py:3252-3262`; empty-day contradiction `runner/engine.py:1200-1238` |
| inline fallback | boost route timed out, but the current frame is a readable task surface | enumerate that surface, record `route_error`, continue; a non-surface frame stays empty/open | open if the roster is incomplete | `runner/engine.py:2686-2729`; `tasks/discovery.py:3149-3270` |
| coverage sample (#149/#165) | no dispatchable row remains but the union does not yet cover every claimable family | fire the shortcut, absorb one fresh sample, repeat until covered or the no-growth bound; `sample_bound_mid_growth` is named separately | open while a claimable family is unseen | `runner/engine.py:1502-1547`, `369-563`; `docs/05-app-knowledge.md` §4d |
| warm start on foreground loss | browse destination is a launcher/non-app surface, before or after the GO press | record the loss, warm-start `FirstActivity`, return through the shortcut, fail `foreground_lost_pre_action` when no tap was issued or `foreground_lost_after_action` after a tap; never claim completion | open (task failed) | `tasks/browse.py:1467-1481`, `1563-1599`; `runner/device.py:292-302` |
| blacklist | a task failed `AECOINS_MAX_TASK_ATTEMPTS` times (default 2) | skip the row until the next local day, name it in `Skipped` and the report; rest of roster continues | open — retryable failures keep the day open | `runner/engine.py:1763-1786`, `4209-4249` |
| abort | `dangerous_control`, `balance_decreased`, unrecoverable `unexpected_screen`, device/account/control fault | `RunAborted` propagates through executor/cleanup; safety guard disarms after the first abort; write abort frame and report | yes — run stops, no night decision | `runner/engine.py:1916-1931`, `1982-1997`; `runner/safety.py:81, 149-151` |
| budget stop | wall clock, task cap or pass cap | stop the walk, record `budget_exhausted`, write skipped rows with the bound, still return to coins and report | no; open if work remains | `runner/engine.py:1397-1412`, `1449-1453`, `1548-1562`, `1640-1659` |
| dormancy settlement | a claimable family unseen in every trustworthy read for the configured days | mark `not_offered` with streak/sample count; stop blocking completion; still probe every retry interval and clear on a sighting | no — may close the night | `runner/engine.py:4951-5109`, `4933-4948`; `tasks/families.py:31-53` |
| reconcile from sheet (#193) | a row is drawn claimed while the stored count is lower | raise the stored count to the catalogue bound; later runs see it as settled; a live action in any sample withdraws the raise | no — settles the family | `runner/engine.py:4652-4748`, withdrawal `4751-4800`; `_with_settled_families` `4620-4640` |
| claimed-row settlement (#198) | an attempt is unproved but the fresh sheet reads the row as claimed | record the completion as `row_claimed`; a row still offering a live `GO` stays a failure | no — settles the family | `runner/engine.py:1684-1701`; `tasks/browse.py:2251-2263` |
| settled split (#191/#199) | an unrecovered split's attributed owner is settled, or every candidate owner is refused/settled | keep the shared action withheld from dispatch; report it as settled evidence, not a blocker | no — settles the split | `tasks/discovery.py:579-680`, applied `931-944`; `runner/engine.py:4445-4468` |
| day-boundary reload (#178) | first run of a local day on a possibly stale page, but only when the pre-normalisation frame was already a known-good coins page | force a shortcut reload; if unproved, optional cold start; require a loading frame, balance change or badge change; block dispatch on an unproved all-claimed frame. A dirty start that start normalisation had to reset skips this reload (#210) | yes on an unproved frame (`StateTimeout` → `FAILED`); otherwise no | `runner/engine.py:5405-5501`, `1168-1183`; cold start `runner/device.py:307-320` |
| acted-row re-check | a prior run acted without proof | re-read the fresh row first; claimed/gone becomes `already_done` with no tap; unreadable stays retryable; only a still-claimable row is retried | no; open if unreadable | `runner/engine.py:2892-2937`, `3009-3080`, `3083-3098` |
| pass restart / progress rule | a pass dispatched or revealed work | allow another sweep; stop after two consecutive no-progress passes or the absolute ceiling | no; open if rows remain | `runner/engine.py:3935-3963`, `1441-1477`, `1548-1587` |

### 3.3 Code/doc contradictions recorded (not papered over)

1. **`unsupported_geometry` has no producer in `src/`.** The enum and table name it
   (`runner/failures.py:111, 178-185`), `classify_exception()` can translate
   `UnsupportedGeometry` (`356-357`), and the runbook documents it, but
   `grep -RIn 'UnsupportedGeometry' src/aliexpress_coins` finds only the class, the import and the
   classifier — nothing raises it. A different portrait geometry is currently handled by the
   perception profiles, not by this code. This is recorded here; follow-up
   [#209](https://github.com/alexmi256/aliexpress-coins/issues/209) decides whether to add a
   producer or retire the code. ❓ The table row is still complete against the enum, but the code
   path is unreachable in this build.
2. **`docs/02-architecture.md` "Not built / descoped" grouped the shortcut executor with the
   descoped setup families.** `coins_shortcut_visit` is implemented and dispatched
   (`runner/engine.py:643-658`, `tasks/shortcut.py:246-662`), and the widget visit fires once per
   run (`runner/engine.py:1074-1107`). Only the `coins_shortcut` setup row and the `coins_widget`
   row remain `no executor`. The `02` bullet is corrected in this change; the diagram above is the
   authoritative shape.
3. **`02` and `05` describe the route before `balance-before`; the engine reads `balance-before`
   before discovery.** `_record_balance_before()` itself uses the bounded shortcut return, then
   discovery fires the shortcut and the widget (`runner/engine.py:1184-1198`, `5250-5263`;
   `tasks/discovery.py:3244-3248`). The text is corrected with a link/note in `02`; the exact order
   is the diagram in §1.2.
4. **`Status: completed` is not `Night: complete`.** All six timing runs are `completed` or
   `failed` with `Night: open`; the report status describes the walk, while `_night_record()`
   decides the day (`runner/engine.py:4471-4521`). Operators should read both lines.
5. **The failure-code and executor counts were stale.** `README.md` said "one of 16 typed failure
   codes" and `docs/02` said "the six task executors". The enum now has 19
   (`runner/failures.py`, including `notification_grant_unavailable` from #228) and `DISPATCH_TABLE`
   has seven (`runner/engine.py`: sign-in, quiz, browse, browse-and-wait, item-tap, shortcut visit,
   notification). Both sentences are corrected in this change.
6. **The #178 day-boundary reload is skipped on a dirty start.** The guard at
   `runner/engine.py:1168-1170` tests `start_frame`, which is captured **before**
   `_normalise_start()` runs at `1158-1167`. If the app was left on a boost sheet, product page or
   launcher, start normalisation resets it to the coins page, but the pre-reset frame was not
   known-good, so `_refresh_day_boundary()` never runs. A mixed stale coin page (some rows still
   dispatchable) can then be dispatched without the #178 proof; only the all-claimed case is
   caught later by the empty-day contradiction path (`1200-1238`). This is a path-only recovery,
   not a diagram omission; follow-up
   [#210](https://github.com/alexmi256/aliexpress-coins/issues/210) decides whether to judge the
   post-normalisation frame and adds the dirty-start regression test.

## 4. Where the time goes

### 4.1 Run ids and accounting

These are the six most recent runs that dispatched at least one task, read from the `runs` volume.
`used` is the report's `budget_used_seconds`; `task s` is the sum of the per-task `seconds` in
`summary.md`; `dwell` is the sum of the measured timer-chip waits from `browse_task.chip.elapsed`
in `run.jsonl`. `pre`, `gaps` and `post` are timestamp differences in `run.jsonl`; `gaps` is the
sum of every interval between one task's `task_outcome` and the next task's start
(`task_outcome.time - seconds`). All times are seconds.

| run id | status | budget used / total | passes | roster samples | tasks | task s | measured dwell | in-task other | pre-task | inter-task gaps | post-task | night |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `20261201T100728Z` | completed | 890.3 / 1200 | 6 | 13 | 11 | 522.6 | 82.3 | 440.3 | 89.3 | 244.9 (10 gaps) | 34.6 | open |
| `20261202T100653Z` | failed | 1160.1 / 1200 | 6 | 18 | 16 | 665.1 | 71.9 | 593.2 | 93.1 | 369.5 (15 gaps) | 32.6 | open |
| `20261203T101629Z` | failed | 1208.6 / 1200 | 3 | 14 | 13 | 828.5 | 77.0 | 751.5 | 85.2 | 295.5 (12 gaps) | 0.0 | open |
| `20261203T103804Z` | failed | 459.8 / 1200 | 1 | 4 | 2 | 317.6 | 62.2 | 255.4 | 86.1 | 23.1 (1 gap) | 33.2 | open |
| `20261203T123115Z` | failed | 540.0 / 1200 | 3 | 6 | 4 | 353.5 | 69.2 | 284.3 | 84.1 | 70.2 (3 gaps) | 32.2 | open |
| `20261203T124039Z` | completed | 320.9 / 1200 | 3 | 7 | 2 | 85.9 | 28.1 | 57.8 | 85.5 | 23.6 (1 gap) | 126.3 | open |

How to read this table:

- **Waiting vs acting.** `dwell` is the only in-task wait the logs isolate: the timer chip on a
  `browse_wait` page. `in-task other` is the remaining task seconds, mostly navigation, OCR,
  detail/BACK or search rounds. `pre-task` is hygiene, warm start, normalisation, balance-before and
  the first roster read. `inter-task gaps` are the post-attempt re-observe/return/read windows;
  at **22.9–31.6 s** each they are the largest repeated overhead. `post-task` is the final return,
  any coverage restarts, night decision, report and notification.
- The default warm-up is **10 s** (`AECOINS_APP_SETTLE_SECONDS`, `runner/config.py:163-166`), plus
  the default **1 s** settle. Hygiene itself ends at **15.2–17.7 s** after `run_started`; the first
  task does not start until **84.1–93.1 s** because of the reload and first roster read.
- The first `Earn more` tap is swallowed in **every** selected run; the retry is logged as
  `boost_retap` at **7.0–10.7 s** (`20261201T100728Z` 8.9 s, `20261202T100653Z` 7.0 s,
  `20261203T101629Z` 8.5 s, `20261203T103804Z` 7.1 s, `20261203T123115Z` 8.6 s,
  `20261203T124039Z` 10.7 s).
- `20261203T101629Z` used **1208.6 s** of a 1200 s budget because the in-flight task overran by
  8.6 s; that is the task-budget seam cutting a sleep/capture, not a new bound
  (`runner/engine.py:2802-2847`). Its 13th dispatch is the in-flight budget abort (133.9 s);
  `summary.md` lists it as an aborted task, so `tasks` and `task s` here include it. `post-task` is
  0.0 s because the run finished as that task was cut off, not after a separate cleanup window.
- `20261203T124039Z` has only two tasks but **126.3 s** post-task: four `surface_restart` events
  after the last task. That is coverage sampling after the useful work, not task time.

### 4.2 Per-family seconds and outcomes

Every dispatched row from the six runs above is listed in the folded table; this summary groups it
by family. `daily_checkin` has no separate row because it shares the `boost_checkin` dispatch
(`runner/engine.py:3688-3750`). `notifications`, `coins_widget` and `learn_to_save` were not
dispatched in these runs, so their timings are ⬜ unknown.

| family | dispatches | median s | range s | outcomes |
|---|---:|---:|---:|---|
| `boost_checkin` (includes `daily_checkin`) | 3 | 21.7 | 20.1–23.7 | completed ×3 |
| `coins_quiz` | 3 | 40.0 | 39.6–41.9 | completed ×3 |
| `coins_shortcut_visit` | 3 | 60.7 | 53.2–63.0 | completed ×3 |
| `recently_viewed` | 2 | 82.2 | 40.8–123.5 | completed ×2 |
| `search_for_what_you_love` | 3 | 56.1 | 55.1–57.9 | completed ×3 |
| `shopping_credits_checkin` | 4 | 133.1 | 69.7–157.5 | completed ×1, failed ×3 |
| `sponsored_items` | 21 | 40.4 | 20.5–160.1 | completed ×18, failed ×2, aborted ×1 |
| `super_discounts` | 2 | 42.2 | 41.6–42.8 | completed ×2 |
| `surprise_items` | 7 | 2.5 | 2.1–153.7 | completed ×3, skipped ×4 |

The `surprise_items` median is misleading: the four 2.1–2.5 s rows are stale-row
`row_vanished` skips, while the three real visits took **133.6–153.7 s**. `shopping_credits_checkin`
is the widest real family: **69.7 s** on an unexpected screen, **128.4 s** on the one completion,
and **137.8–157.5 s** on the two `no_change` failures. `sponsored_items` has a long tail from two
failed rounds (**160.1 s**, **50.9 s**) and one in-flight budget abort (**133.9 s**).

<details>
<summary>Per-dispatch table behind §4.2 (run id, task number, key, outcome, evidence, seconds)</summary>

| run | # | key | outcome | evidence | seconds |
|---|---:|---|---|---|---:|
| `20261201T100728Z` | 1 | `boost_checkin` | completed | absent_boost_row,absent_control | 20.1 |
| `20261201T100728Z` | 2 | `coins_quiz` | completed | row_gone | 39.6 |
| `20261201T100728Z` | 3 | `surprise_items` | completed | counter_complete | 153.7 |
| `20261201T100728Z` | 4 | `search_for_what_you_love` | completed | progress_complete | 55.1 |
| `20261201T100728Z` | 5 | `sponsored_items` | completed | progress_advanced | 40.5 |
| `20261201T100728Z` | 6 | `coins_shortcut_visit` | completed | balance_delta | 53.2 |
| `20261201T100728Z` | 7 | `sponsored_items` | completed | progress_advanced | 30.6 |
| `20261201T100728Z` | 8 | `sponsored_items` | completed | progress_advanced | 27.6 |
| `20261201T100728Z` | 9 | `sponsored_items` | completed | progress_advanced | 30.5 |
| `20261201T100728Z` | 10 | `sponsored_items` | completed | progress_advanced | 29.8 |
| `20261201T100728Z` | 11 | `sponsored_items` | completed | row_gone | 41.7 |
| `20261202T100653Z` | 1 | `boost_checkin` | completed | absent_boost_row,absent_control | 23.7 |
| `20261202T100653Z` | 2 | `coins_quiz` | completed | row_gone | 40.0 |
| `20261202T100653Z` | 3 | `surprise_items` | completed | counter_complete | 137.5 |
| `20261202T100653Z` | 4 | `search_for_what_you_love` | completed | progress_complete | 57.9 |
| `20261202T100653Z` | 5 | `recently_viewed` | completed | row_gone | 40.8 |
| `20261202T100653Z` | 6 | `sponsored_items` | completed | progress_advanced | 31.2 |
| `20261202T100653Z` | 7 | `super_discounts` | completed | row_gone | 42.8 |
| `20261202T100653Z` | 8 | `shopping_credits_checkin` | failed | unexpected_screen | 69.7 |
| `20261202T100653Z` | 9 | `coins_shortcut_visit` | completed | balance_delta | 63.0 |
| `20261202T100653Z` | 10 | `surprise_items` | skipped | row_vanished | 2.1 |
| `20261202T100653Z` | 11 | `sponsored_items` | completed | progress_advanced | 27.8 |
| `20261202T100653Z` | 12 | `surprise_items` | skipped | row_vanished | 2.2 |
| `20261202T100653Z` | 13 | `sponsored_items` | completed | progress_advanced | 29.3 |
| `20261202T100653Z` | 14 | `sponsored_items` | completed | progress_advanced | 20.5 |
| `20261202T100653Z` | 15 | `sponsored_items` | completed | progress_advanced | 33.6 |
| `20261202T100653Z` | 16 | `sponsored_items` | completed | row_gone | 43.0 |
| `20261203T101629Z` | 1 | `boost_checkin` | completed | absent_boost_row,absent_control | 21.7 |
| `20261203T101629Z` | 2 | `coins_quiz` | completed | row_gone | 41.9 |
| `20261203T101629Z` | 3 | `surprise_items` | completed | counter_complete | 133.6 |
| `20261203T101629Z` | 4 | `search_for_what_you_love` | completed | progress_complete | 56.1 |
| `20261203T101629Z` | 5 | `recently_viewed` | completed | row_gone | 123.5 |
| `20261203T101629Z` | 6 | `sponsored_items` | completed | progress_advanced | 31.9 |
| `20261203T101629Z` | 7 | `super_discounts` | completed | row_gone | 41.6 |
| `20261203T101629Z` | 8 | `shopping_credits_checkin` | failed | no_change | 137.8 |
| `20261203T101629Z` | 9 | `coins_shortcut_visit` | completed | balance_delta | 60.7 |
| `20261203T101629Z` | 10 | `surprise_items` | skipped | row_vanished | 2.5 |
| `20261203T101629Z` | 11 | `sponsored_items` | completed | progress_advanced | 40.9 |
| `20261203T101629Z` | 12 | `surprise_items` | skipped | row_vanished | 2.4 |
| `20261203T101629Z` | 13 | `sponsored_items` | aborted | budget | 133.9 |
| `20261203T103804Z` | 1 | `shopping_credits_checkin` | failed | no_change | 157.5 |
| `20261203T103804Z` | 2 | `sponsored_items` | failed | progress_unchanged | 160.1 |
| `20261203T123115Z` | 1 | `shopping_credits_checkin` | completed | row_gone | 128.4 |
| `20261203T123115Z` | 2 | `sponsored_items` | completed | progress_advanced | 133.9 |
| `20261203T123115Z` | 3 | `sponsored_items` | completed | progress_advanced | 40.4 |
| `20261203T123115Z` | 4 | `sponsored_items` | failed | progress_unchanged | 50.9 |
| `20261203T124039Z` | 1 | `sponsored_items` | completed | progress_advanced | 44.6 |
| `20261203T124039Z` | 2 | `sponsored_items` | completed | row_gone | 41.3 |

</details>

### 4.3 Candidate optimisations, ranked (not implemented here)

These are evidence-only. Do not implement them in the documentation change; the point is to choose
with measured seconds, not guesses. Savings overlap (for example, batching sponsored rounds removes
inter-task gaps), so the list is not additive.

| rank | candidate | measured evidence | measured saving | risk |
|---:|---|---|---:|---|
| 1 | Make the post-dispatch re-read a single-frame row check instead of a full re-enumerate/return cycle | 22.9–31.6 s per inter-task gap; 15 gaps = **369.5 s** in `20261202T100653Z` | up to **~185 s** in that 16-task run if half the 24 s median gap is removed; ~60 s on a 6-task night | a lighter check can miss rotation, a lost surface or a badge that has not painted; positive verification must stay |
| 2 | Batch the six `sponsored_items` rounds instead of returning to a full roster read between each | six completed rounds = **185.4 s** (`20261202T100653Z`), **200.7 s** (`20261201T100728Z`); five inter-round gaps ≈ **120 s**; per round 20.5–44.6 s | **~120 s** | the dwell chip is the reward contract; skipping or shortening it loses the round. The row badge/row-gone proof still has to be read |
| 3 | Avoid a second shortcut fire when the task already returned to the coin page; shorten the return poll | measured return route **5.8–23.1 s** per task; 11-task run has ~**90–150 s** of return time | **~40–70 s** | BACK is unsafe on the landing (two BACKs exit); a coin-page marker can be stale or covered by a popup |
| 4 | Trim the coverage restarts after the last useful task when the union is already stable | `20261203T124039Z`: 4 `surface_restart` events and **126.3 s** post-task with only two tasks; `20261202T100653Z` post-task only **32.6 s** | **~96 s** in that run; run-dependent | stopping early can leave a claimable family unseen and keep the night open; required families are not known to be absent |
| 5 | Reduce the pre-task setup: warm-up settle, first balance/roster read | pre-task **84.1–93.1 s**; hygiene ends at **15.2–17.7 s**, including the configured **10 s** app settle; normalise adds ~8 s | **~10 s** from a shorter warm-up, plus whatever a leaner first read can prove | the cold-start/warm-start ordering is measured: forcing the shortcut too early gives the empty boost sheet (`07-navigation-map.md` §1) |
| 6 | Shorten the quiz's result/exit/return waits | quiz **39.6–41.9 s** per question; its return route alone was **15.0–15.7 s** in `20261202T100653Z` / `20261201T100728Z` | **~5–10 s** per quiz | the result page and `Go back` are the proof; shortening the poll can read a loading page and record `result_not_arrived` |
| 7 | Fix the swallowed first `Earn more` tap | `boost_retap` **7.0–10.7 s** in every selected run (6/6) | **~7–11 s** per run | the retry exists because the first tap lands while the page is still settling; tapping earlier may repeat the swallow or hit the wrong target |

Two things are deliberately **not** on the list: sleeping less than the timer chip requires (the
chip is the reward contract), and guessing at a missing row or a dangerous control (the deny list
and positive verification are the reason this project can run unattended).

## 5. What could not be cited, and how to keep this document honest

- **Unobserved families.** `notifications`, `coins_widget` and `learn_to_save` had no dispatch in
  the six timing runs. Their machines are ⬜ inferred from code and fixtures; their seconds are
  unknown. A future run that offers them should add its run id to §4.
- **Unreachable failure code.** `unsupported_geometry` is complete in the enum/table but has no
  producer in `src/`; §3.3 records it rather than drawing an arrow nobody can point at.
- **Path-only recovery.** The #178 day-boundary reload is skipped when start normalisation had to
  reset a dirty first frame; §3.3 records the gap and the diagram draws both the reload edge and
  the skip. Follow-up [#210](https://github.com/alexmi256/aliexpress-coins/issues/210) owns the
  decision.
- **Widget credit.** The additive visit is drawn as evidence only; whether it credits the
  `coins_widget` row is still ❓ (`docs/05-app-knowledge.md` §8).
- **Mermaid rendering.** All **14** `mermaid` blocks in this document were rendered with
  `@mermaid-js/mermaid-cli` 12.2.0 (headless Chromium) while this change was prepared; every block
  produced an SVG with no parse error. The blocks use only `stateDiagram-v2`, ASCII state ids,
  `state "..." as id` labels, and plain edge labels. If a renderer upgrade rejects one, fix the
  block rather than removing the diagram.
- **Timing method.** Task seconds come from `summary.md`; dwell and phase splits come from
  `run.jsonl`. `run.jsonl` timestamps are wall-clock, so a clock jump can distort a gap; no such
  jump was seen in these six runs. The `task_outcome` start is `time - seconds`, which is the
  engine's own task start (`runner/engine.py:1594-1595, 1675`).
- **Regenerate.** Re-run the commands at the top, then recompute the table. If a run id disappears
  from the volume, delete its row rather than estimating it. If a transition changes, update the
  diagram and the `file:line` in the same change; a diagram without a citable source is not
  allowed in this document.
