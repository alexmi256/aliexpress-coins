# 05 — What the app actually does

Observed behaviour of AliExpress `8.180.1` on the reference tablet (`T3_US`, Android 15, Canada /
`en`). Measured 2026-11-19 through 2026-12-04; reviewed flow fixtures live under `tests/data/flows/`.

Legend: ✅ observed · ⬜ inferred from an observation · ❓ unknown.

## 1. One wallet balance; the redeemable-credit row is gone ✅

| balance | UI labels | notes |
|---|---|---|
| coins | `Coins`, `<n>`, `worth C$0.0x`, `+6` | ~100 coins ≈ C$1; check-in paid +2 coins. The wallet card now also carries `Use coins, save more` and `100 coins ≈ C$1.46` instead of the redeem row. |
| coin credits (legacy layout only) | `Coins credits to redeem`, `C$0.00` | Separate redeemable balance on frames captured before 2026-12-04; quiz paid +6 coins and +US$0.01 credit. The 2026-12-04 capture has no such row. |

The coin page's identity is structural, not promotional: the `Coins` header, the `Daily coins`
section heading and a wallet balance line (`<n>` with `worth C$…` below it) classify the page. The
older `Coins credits to redeem` row is still accepted as the second variant because the app's
layout rollout is staged per account (#215). A loading skeleton that paints `Coins`, a product
page that mentions coins, a boost sheet over the page and the Account card are not the coin page.

## 2. Entry points & page variants ✅

| route | how | settles on | notes |
|---|---|---|---|
| **shortcut deep link** ✅ | `am start -a android.intent.action.VIEW -d 'aliexpress://goto?url=https%3A%2F%2Fm.aliexpress.com%2Fp%2Fcoin-index%2Findex.html'` | `AdcActivity` (`coinindex`) | **Primary route.** Works with `coinsPromotion` uninstalled; must target a warm app (§4b). |
| **widget visit** ✅ | synthesised click intent (`from=widget&aewidget_*`), fired once per run after the shortcut (#205) | `AdcActivity` | Landed on `AdcActivity` in live run `20261203T153623Z`; a manual probe rendered the `Collect` control and inline rows. The run installs no widget: only the visit intent is replayed. |
| **Account card** ⚠️ | Account tab → promo card | varies | Rotates between coins and coupon cards; not implemented. |
| bare `/p/coin-index/` ❌ | `am start -d https://www.aliexpress.com/p/coin-index/…` | blank WebView | Missing `aliexpress://goto?url=` wrapper. |

`AdcActivity` renders either the **plain/shortcut** layout (header, wallet card, `Daily coins`
streak, mini-game tiles, feed — inline task rows may be absent), the **widget** layout (adds
`Collect` and inline rows; selected by the synthesised widget visit, #205), or the **inline
summary** layout: a `Daily coins` summary whose task lines are an entry point, not a dispatchable
list (§4f). Since 2026-12-04 that summary can print `Day 11` / `Today` / `Day 13` chips and no
`days streak` caption; the discriminator is an unfinished catalogued row with no per-row action,
not the caption (#215). Because inline rows are conditional and the summary is entry-only, the
runner opens the fuller `Earn more coins` sheet (older layout: `Coins boost`) and treats inline
rows as a partial subset.

## 4. The task surface ✅

Tasks appear inline and on the boost sheet — `Coins boost` before 2026-11-29, `Earn more coins`
after it (both accepted, §4f). The roster is server-driven and rotates between loads (e.g.,
`Browse surprise items` rotated to `Search for what you love` after completion).

| task | subtitle | reward | progress | policy / executor |
|---|---|---|---|---|
| Daily check-in *(boost row)* | Finish today's check-in | +1 | — | allowed: `sign_in` (`signin.py`) |
| Take the coins quiz | — | +3~6 coins, +0~US$0.01 | — | allowed: `quiz` (`quiz.py`) |
| Learn to save money with Coins Credits | Stack with coins, coupons and other discounts | ❓ | — | allowed: `browse_wait` (`browse.py`); subtitle ⬜ from old recon; **not offered in any #159 sample**, contract ❓ (§4e) |
| Explore sponsored items | Browse, shop and save | +1 | `1/6` | allowed: `browse_wait` (`browse.py`) |
| Browse recently viewed items | Coins deal on viewed, in-cart items | +1 | — | allowed: `recently_viewed` (`browse_wait`, `browse.py`); measured #116 |
| Check in to win Shopping credits | Don't forget to check in today! | — | — | allowed: `browse_wait` (`browse.py`) |
| Browse surprise items | Tap 3 items on this page to earn coins | +1 | `0/2` | allowed: `item_tap` (`surprise.py`) |
| Turn on notifications | Stay informed when rewards drop | +1 | — | allowed: `notification` (`notifications.py`) |
| Add a coins shortcut | One tap away from your daily rewards | +1 | — | catalogued `shortcut`; descoped (#27, skipped `no executor`) |
| **Visit the page via coins shortcut** | Unlock a daily surprise | +1 | — | allowed: `shortcut_visit` (`shortcut.py`); accepts the shortcut sheet, uses the launcher item, verifies +1 and removes the pin (#130, #158) |
| Add & start using our widget | Add our widget to your homescreen to use | +1 | — | catalogued `widget`; the run visits the widget layout additively once per run (#205), but the row still has no executor (`no executor`). The first post-fire read on 2026-12-03 showed it already claimed, but there was no pre-fire read, so whether the visit credited it remains ❓ |
| Search for what you love | Earn by using keywords to explore items | +1 | `0/2` | allowed: `browse` (`search.py`) |
| View Super discounts | Check out this page for 15 seconds | +1 | `0/3` | allowed: `super_discounts` (`browse_wait`, `browse.py`); three rounds |
| Place an order on this page | Each order grants you rewards | — | `0/3` | **refused** (`spending_order`) |
| Add 5 items to your cart | — | — | — | **refused** (`spending_cart`) |
| Water to win a US $0.10 prize | Water your tree in Prize Land | — | — | **refused** (`currency_water`) |
| Share coins with friends | Win rewards together | — | `0/3` | **refused** (`social`) |
| *coin page only:* Merge Boss / Play & Earn / Prize Land | — | +30 / +900 | — | **refused** (games) |

Explicit deny rows sit beside allowed rows with identical `GO` buttons — enforcing the deny
list at dispatch is mandatory. `Search for what you love` has its own search-submission executor
(#108/#142). `Browse recently viewed items` is a measured `browse_wait` row: its timer chip and
land-then-return completion contract are recorded in §5.

### 4b. The stuck state (`empty_boost`) ✅

- **Detection:** boost sheet header (`Coins boost` or `Earn more coins`) + `"There's nothing here yet"` + zero task rows (never a
  legitimate empty day because refused tasks are always listed).
- **Cause:** firing the shortcut intent as a **cold start** (`force-stop` → intent: 4/4 empty;
  `FirstActivity` + ~10 s settle → intent: 2/2 populated; warm app + intent: 3/3 populated).
- **Runner rule:** warm-start first; on `empty_boost`, re-enter via the warm shortcut route.

### 4c. The boost list scrolls ✅

The `Coins boost` list is one scrollable surface; its first frame is only a screenful. On 2026-11-24 the
`Visit the page via coins shortcut` and `Share coins with friends` rows were both below the fold, which is
why the old first-frame roster never named them. Discovery now swipes down with the existing
viewport-relative gesture (no pixel constants), stops on a stable frame or on a frame that adds no new
title, merges frames by title, and restores the list to the top before live dispatch (#130). The bound is
`MAX_ROSTER_SCROLLS = 8`; a list still changing at that bound is reported, not silently accepted.
Leaving the boost surface during a swipe is also reported as an incomplete read, and absence only
proves a row is gone after a read that was proved complete.

The sanity check now compares every `GO` seen across the scrolled frames with the actions a roster
entry owns. `unassigned_action_count` counts every action no entry owns, including a split-failure
orphan: when a known title shares one OCR box with another card's copy, its shared action is withheld
instead of being handed to the container row, so it counts as unassigned and can never dispatch. If
the shared action was found on a row with a different title, the failure's `attributed_to` names that
row and the roster warning repeats it; the control is still withheld. When that attributed row is
refused, denied, blacklisted, excluded or already claimed, the failure is `settled`: the withhold is
recorded as evidence but does not keep the roster incomplete or the night open (#191). Only a split
attributed to a row that could still dispatch remains `blocking`; `blocking_unassigned_action_count`
separates the two from the raw orphan count. A button that never becomes a row in any frame likewise
stays unassigned and appears as `GO button(s) across N frame(s) but ... task action(s) were not
enumerated`; one screenful is no longer enough to call the list clean.

Every production read now proves its **top** before scanning downward, whether the sheet was
already open or was just re-opened by `Earn more`. A sheet can restore the app's remembered scroll
position, and a downward scan from there silently omits every row above it; the 2026-12-04 read
that saw the lower rows but neither top row is issue #221. If the upward restore cannot prove a
stable top within its bound, the roster is marked `scroll_start_unconfirmed`, reports that rows
above the scan may be unread, and cannot be a complete enumeration or close the night.

### 4d. The boost sheet is sampled, not a fixed list ✅/⬜/❓ (#149)

The sheet's row set is not a fixed list. Measured on 2026-11-26 on the same account and modal;
sanitized full frames are
[`boost_rotation_issue_149_first_read.png`](../tests/data/flows/boost_rotation_issue_149_first_read.png),
[`…_open_36m.png`](../tests/data/flows/boost_rotation_issue_149_open_36m.png),
[`…_top.png`](../tests/data/flows/boost_rotation_issue_149_top.png),
[`…_scrolled.png`](../tests/data/flows/boost_rotation_issue_149_scrolled.png) and
[`…_bottom.png`](../tests/data/flows/boost_rotation_issue_149_bottom.png). Exact capture times,
source files, commands and hashes are in
[`boost_rotation_issue_149_observation.json`](../tests/data/flows/boost_rotation_issue_149_observation.json).

- **The top set did not change while the sheet stayed open ❓.** The first read at 14:45:48Z read
  `Explore sponsored items` (`4/6`), `Browse surprise items` (`1/2`), `Place an order on this page`,
  `Add 5 items to your cart`; the same open modal read the same four rows at 15:22:04Z
  (`…_first_read.png`, `…_open_36m.png`). The app hides the status-bar clock, so the interval comes
  from the command log and file timestamps, not an on-frame clock; the elapsed-time test is
  therefore **❓**, not a timer measurement.
- **A simple close/re-open produced the same top set ✅.** Closing with the header arrow and tapping
  `Earn more` again at 15:22:10Z produced a frame byte-identical to the 15:22:04Z capture, so it is
  not kept as a second fixture; the provenance JSON records the duplicate hash and command.
  Reloading the whole page through the shortcut route produced the same top set at 15:23:02Z
  (`…_top.png`).
- **Scroll position changes what one read sees ✅.** One viewport scroll exposed
  `Water to win a US $0.10 prize` and `Share coins with friends` (`…_scrolled.png`, 15:23:08 UTC);
  further scrolls exposed `Browse recently viewed items`, `Add & start using our widget` and
  `Turn on notifications` (`…_bottom.png`), then stopped on a stable frame ✅. The read before the
  scroll and the read after it therefore differ, but the measured cause here is the scroll, not a
  timer. Holding the bottom for three minutes and then closing/re-opening and scrolling back to it
  produced the same bottom set at 15:26:41Z ✅.
- **`View Super discounts` was read and completed before this measurement ✅.** Run
  `20261126T100143Z` (a different worktree using the pre-#149 code) recorded
  `policy_decision key=recently_viewed allow` at 10:06:35Z; its post-tap frame already listed
  `View Super discounts` / `Check out this page for 15` / `GO` / `seconds` on the same
  `boost_page`. It then recorded `policy_decision key=super_discounts allow` at 10:08:48Z, tapped at
  `(1007,1830)` at 10:08:49Z, and recorded
  `task_outcome key=super_discounts outcome=completed verification=row_gone seconds=53.427
  recorded=true` at 10:09:40Z. The row is therefore absent from the 14:45–15:27Z sheet because it
  was **already claimed for the day**, not because the app never offered it; a second live
  completion in the same day cannot be produced. That run proves the row exists on the device; it
  is **not** evidence for the new rotation rule, because it predates the change.
- **The later read is consistent with that claim ✅.** Run `20261126T152715Z` read the sheet twice
  (`rotation.samples: 2`, `agreeing_samples: 2`) after the 10:08Z claim, found no Super-discounts
  row, reported `super_discounts` under `not seen in any read`, and left the night open
  (`incomplete_roster`) rather than claiming a complete day. That run used an isolated temporary
  state that did not carry the 10:08Z completion; with the real day state the carve-out now reports
  it as already claimed instead of unseen. The earlier in-place swaps in
  `20261125T175208Z`'s roster log (`Check in to win Shopping credits` → `Water …` between
  observations 2 and 5) are still best explained by a server refresh on load/completion ⬜; an
  in-place swap while the same frame is left open was not reproduced today ❓.

The runner therefore treats every readable read as one rotation sample, merges samples by
catalogue key (normalised title for refused rows), and samples until the union covers every catalogue
family still claimable today or until a bounded run of fresh samples adds no new family (#165).
Whole-sample equality is neither necessary nor sufficient: the sheet rotates, so identical
photographs never arrive, while a stable but small window can still omit a claimable family. The
total-sample backstop is derived from the number of dispatchable catalogue families, never from the
pass or dispatch budget: those measure different work. For a large, genuinely rotating catalogue the
honest limit is the wall-clock budget, and a backstop reached while the union is still growing is
reported as `sample_bound_mid_growth`, not conflated with `incomplete_roster` (#177). The
report names the sample count, the union size after each sample, how many new families each sample
added, the sample in which each family first appeared, and why sampling stopped. It is a fresh open,
not one photograph, that may end the sampling; a lost surface or unreadable roster keeps the night
open. A catalogue family no read saw is **not** silently equated with "the app had nothing": while
the absence is still ambiguous it is `unread` and makes the roster incomplete and the night
`INCOMPLETE_ROSTER`. The first carve-out is a
family already completed to its daily limit in the day state — its absence is expected because it
was claimed earlier today. Those families are still named in the report as already claimed, not as
unseen. `super_discounts` is the motivating case: run `20261126T100143Z` claimed it at 10:08Z, so its
absence from every later sheet is expected, while an unseen and unclaimed family keeps the day open
(#149). A partially completed repeatable family is a second, narrower carve-out (#181): when a
complete, bottomed-out read no longer offers it, the report says `no_more_rounds_families` instead of
claiming another round is available, because the day's limit is what the sheet offered. A partial
read proves nothing and leaves it unseen. A family the sheet did still offer with a live `GO` is
`offered_unclaimed_families`, a real failure kept distinct from both. The second carve-out is
dormancy (#161): after `AECOINS_FAMILY_DORMANCY_DAYS` (default 7,
floor 3) consecutive complete days with no sighting, the family is reported as `not_offered` and
stops blocking completion, while remaining named with its `missed_days`/`samples`, and gets one
explicit extra sample every `AECOINS_FAMILY_RETRY_DAYS` (default 7). The ordinary nightly read still
catches a return; a sighting clears the record and resumes normal dispatch immediately.

### 4e. `learn_to_save` was not offered in the #159 sample window ❓

The catalogue keeps `learn_to_save`; absence from a rotating sheet is not proof that the family was
removed. The coin page and a freshly re-opened, fully scanned `Coins boost` sheet were sampled 15
times on 2026-11-26, in three batches around the same settled 130-coin day:

| batch | first sample (UTC) | last sample (UTC) | samples |
|---|---|---|---|
| 1 | `21:42:45.242` | `21:48:59.346` | 7 |
| 2 | `22:07:11.813` | `22:08:19.992` | 2 |
| 3 | `22:26:23.873` | `22:30:44.184` | 6 |

Each sample fired the shortcut route, tapped `Earn more`, and scanned the sheet from the top until a
stable bottom. Every sample read the same ten rows: `Place an order on this page`,
`Add 5 items to your cart`, `Water to win a US $0.10 prize`, `Share coins with friends`,
`Explore sponsored items` (`6/6`), `Browse surprise items` (`2/2`), `Browse recently viewed items`,
`Add a coins shortcut`, `Add & start using our widget` and `Turn on notifications`.
`Learn to save money with Coins Credits` never appeared on the coin page or in any sheet frame. The
observation JSON also records the inline coin-page titles read in each sample; they were
`Place an order on this page`, `Add 5 items to your cart` and `Water to win a US $0.10 prize`, never
the learn-to-save row. The complete per-sample timestamps and distinct rows, source captures, hashes
and masking rectangles are
in [`learn_to_save_issue_159_observation.json`](../tests/data/flows/learn_to_save_issue_159_observation.json);
the reviewed top and bottom frames are
[`learn_to_save_issue_159_sheet_top.png`](../tests/data/flows/learn_to_save_issue_159_sheet_top.png)
and [`learn_to_save_issue_159_sheet_bottom.png`](../tests/data/flows/learn_to_save_issue_159_sheet_bottom.png).

| claim | status | evidence |
|---|---|---|
| the row is offered today | ❓ | absent from all 15 full reads; the catalogue still regards it as claimable |
| destination page | ❓ | never opened |
| what counts as progress | ❓ | never observed |
| badge / `N/M` counter | ❓ | never observed |
| return route | ❓ | never observed |
| timer / dwell timing | ❓ | no timer chip observed |
| reward amount | ❓ | no balance movement tied to this family |
| catalogue retention | ✅ | still an allowed `browse_wait` row; after the configured complete-night threshold it is reported `not_offered`/dormant rather than blocking every night (#161) |
| historical “paid +1” note | ⬜ | 2026-11-20 operator prose with no retained frame; not a measured contract |

A live run in this work (`20261126T223057Z`) read the sheet with only `learn_to_save` still
claimable, did not find the row, moved the balance `130 -> 130`, and named `learn_to_save` under
`unread_families` with `confirmed: false`. It stopped `budget` after two consecutive no-progress
passes; `surface_incomplete` was raised because the already-claimed `Browse recently viewed items`
row and the `Add & start using our widget` row (skipped `no executor`) had no readable card
structure, and the sheet did not produce two agreeing reads. It is an honest exclusion observation,
not a completed night. The catalogue row is deliberately **not** removed to make a night complete.

**Bounded dormancy (#161).** One absent night is still `unread`, but a family absent from every
complete read for `AECOINS_FAMILY_DORMANCY_DAYS` consecutive local days (default 7; startup floor 3)
is reported as **`not_offered`** and becomes dormant. Its evidence — `unseen_since`, the number of
consecutive unsighted days, the readable samples in that streak and zero sightings — is written to
`run.json`, `summary.md` and the day state. It stops keeping the night open, and gets one explicit
extra sample every `AECOINS_FAMILY_RETRY_DAYS` (default 7); the ordinary nightly read still catches
a return and a sighting clears dormancy immediately, making the row dispatchable again. If the
probe sample cannot be read, the cadence is not advanced. A pass that lost the boost surface or
had unreadable rows records no absence: that is the #149 regression guard, and it still makes the
roster incomplete. The label strings are **not** known to be stale: the #159 frames contain no row
resembling either the title or the subtitle, so there is nothing for OCR to match. The title and
subtitle prefixes are kept as additional patterns so a changed suffix still matches if the row
returns; the full copy remains unmeasured (§4e table: row offer ❓).

### 4f. The 2026-11-29 layout: `Earn more coins` and the inline summary ✅/⬜/❓ (#183)

The app changed underneath the collector on 2026-11-29. The change is server-side and was measured
on the reference account in run `20261129T192349Z`; the issue's screenshots are
`20261129-after-run.png` (inline page) and `20261129-earnmore.png` (the sheet). Supervised runs
`20261129T202058Z`, `20261129T202715Z` and `20261129T205320Z` then recognised the new sheet, read
11–13 rows across its scroll, claimed `sponsored_items` (six rounds) and `surprise_items`, and
returned to the summary. The two live frames committed here are
[`earn_more_coins_issue_183_sheet.png`](../tests/data/flows/earn_more_coins_issue_183_sheet.png) and
[`inline_summary_issue_183.png`](../tests/data/flows/inline_summary_issue_183.png), captured on
2026-11-29 after the supervised run and masked for account data
([`tests/data/flows/README.md`](../tests/data/flows/README.md)).

| fact | status | evidence |
|---|---|---|
| the boost sheet header is now `Earn more coins` | ✅ observed | the 2026-11-29 sheet screenshot and the run's route timeout for the old header; no `Coins boost` text on the new sheet |
| the old `Coins boost` header still works as a fallback | ⬜ inferred | the change may be staged per account; both headers are accepted and the old fixture still classifies |
| the sheet shows four rows on its first screenful and scrolls to more | ✅ observed | the live sheet frame shows the first screenful; the roster's scroll read the rows below it (§4c/#149) |
| the four visible rows are `Take the coins quiz`, `Explore sponsored items`, `Browse surprise items`, `Place an order on this page` | ✅ observed | the live 2026-11-29 sheet frame; the same four families appear on the inline summary |
| row `GO` controls are pale yellow and the progress badge is red | ✅ observed | the 2026-11-29 sheet screenshot; the style is never an identifier |
| `GO` is resolved by label/role, so a recolour cannot break dispatch | ✅ enforced | `find_action_in_row` matches the text label; no red/pale-yellow pixel is read. The pale control OCRs as `GO`, `GD` or `OD` (confidence ≈0.5–0.7), so those measured whole-box variants are accepted as the same label. Replayed by `tests/test_issue_183_new_ui.py` |
| a task title split from its button by the taller row is rejoined | ✅ observed / ✅ enforced | the live sheet's title-to-`GO` gap is ≈115 px against a 112.5 px frame-derived band; the roster rejoins a known task title immediately above an action row with no title of its own, so `Take the coins quiz` is not read as `Each correct answer grants you` (#183) |
| the inline page is a four-row `Daily coins` summary | ✅ observed | the 2026-11-29 inline screenshot: four task lines with gold `+1` pills, `Tomorrow` / `Day 9` chips and `7 days streak` |
| the inline summary rows are **not** a dispatch source | ✅ observed consequence | run `20261129T192349Z` dispatched `surprise_items` and `sponsored_items` from the fallback and both failed with `task_surface_unavailable`; those rows are entry points to the sheet |
| the old inline page (rows with `GO`) remains a dispatchable fallback | ✅ observed | the measured pages through 2026-11-26; the classifier only excludes an unfinished catalogued row with no own action |
| the full sheet row set | ✅ observed | live runs `20261129T202058Z` (11 rows), `20261129T202715Z` and `20261129T205320Z` (13 rows across three samples) read `Take the coins quiz`, `Explore sponsored items`, `Browse surprise items`, `Place an order on this page`, `Water to win a US $0.10 prize`, `View Super discounts`, `Check in to win Shopping credits`, `Browse recently viewed items`, `Visit the page via coins`, `Share coins with friends`, `Add & start using our widget` plus partial rotated labels; the four-row screenshot is only the first screenful |
| `sponsored_items` and `surprise_items` were claimable and claimed in live runs | ✅ observed | `20261129T202715Z` completed `sponsored_items` six times (`1/6 → 6/6`, then `row_gone`), and `20261129T205320Z` completed `surprise_items` (`counter_complete`) after the title/button rejoin; both taps used the pale-yellow control read as `GD`/`OD` |

The classifier accepts either sheet header. The inline summary is identified structurally: it is a
coin page with at least one **unfinished catalogued task row carrying no own action**. The `days
streak` caption is optional: the 2026-11-29 layout printed it, while the
2026-12-04 layout prints `Day 11` / `Today` / `Day 13` chips instead. The test deliberately does not
rely on the caption, because the old coin page also had day chips and a `Days streak` caption
(`tests/data/states/coins_search_row.png`). A page with a real `GO` row stays a legitimate roster;
the summary is reported as `inline_summary`, its rows are kept for the report, and
`dispatchable_entries` is empty so no executor can be handed one. The dry run reports
`surface_inline_summary`, and the night stays incomplete instead of claiming an empty day.

**Claimed rows:** a page whose catalogued rows are all at-target (`2/2`, `6/6`) or carry a drawn
claimed marker is a claimed roster, not an entry point, even when it has no `GO`. That keeps a
closed day closed. The reconstruction
[`old_inline_all_claimed_issue_183.png`](../tests/data/flows/old_inline_all_claimed_issue_183.png)
still carries unfinished `0/2` / `0/3` badges without controls, so it remains an entry point and is
reported incomplete rather than as a finished day. No guaranteed work is lost because it offers no
action. A stronger summary-only marker was not observed in the retained frames.

The row→task map carries the surface's own label (`RosterEntry.title` / `surface_label`), so an
executor never searches for a catalogue title the screen does not print. The surprise re-entry path
now takes the dispatched row's label instead of the hard-coded `Browse surprise items`, which was the
second failure in this run when the sheet's wording differed.


After the title/button rejoin and the summary-page balance fix, live run `20261129T220414Z`
completed the shortcut row from the inline summary (`187 -> 188` by `balance_delta`) and exited `0`.
Its night was still `incomplete_roster` only because `daily_checkin`, `learn_to_save` and
`notifications` were not offered in any read; no offered allowed row was left unclaimed.

### 4g. Unknown cards, fragments and the duration heuristic ✅/⬜ (#220)

The 2026-12-04 `Earn more` sheet offered four rows the catalogue did not name. Two reached the roster as
fragments because OCR read the tail of a wrapped card (`Recap"` from `View your Coins Savings Recap`,
`for you!` from `Coupons & shopping credits for you!`). One was a new title (`Daily quiz challenge`), and
one stated its contract in plain text (`Browse this page for 15s to earn`).

**Reconstruction is geometry, not a fuzzy match.** When the action-aware splitter leaves a wrapped
title's first line above the `GO`, discovery gathers the action-less rows from the *same raw OCR
cluster*, within the frame-derived row tolerance and with horizontal overlap, and joins their text
before the catalogue lookup. A different task title or another action ends the card. Only an
exact catalogue phrase (or a plain duration guard below) can turn the joined text into a family.
The catalogue's allow patterns are unchanged; `Recap"` is never fuzzy-matched to a family.

**A stated duration is inferred only after every catalogue rule missed.** A card whose title,
subtitle or another of its own card boxes matches `\b\d+\s*(s|sec|secs|second|seconds)\b` becomes a synthetic
`timed_visit_<label>` `browse_wait` row with `wait_seconds = stated seconds + 5 s` (the measured margin for a chip that
starts during load). The executor still polls the right-edge chip and verifies by the row/badge/
balance evidence; elapsed time or the tap alone is never completion. Unknown rows are denied by
default, so this is the only inferred allow. It does not add a YAML pattern.

**The deny path outranks the heuristic.** If any catalogued deny rule matches, the row stays refused,
whatever duration it states. After that, text containing purchase/cart/order/checkout/redeem/share/
invite/spend language is also kept on the deny path, including `redeem`, which is not a catalogue
deny key. The deny list itself is unchanged.

**A remaining unknown is captured, not hidden.** Each default-deny row produces an
`unrecognised_task` event with its label fragments, subtitle, action glyph, badge, card geometry and
surface, a saved crop of that card under `shots/` (cut from the frame that carried it), and one
summary line naming the unknown families. The event is recorded once per run. The same record is in
`run.json` and the roster block. Deny remains the action: an unknown row is never dispatched.

The loop closes in `specs/tasks.yaml`: a recurring captured label is filed as a measured catalogue
entry on its next sighting (with its duration, destination, badge/return contract measured), at which
point the exact allow pattern replaces the inference for that family.

## 5. Reward mechanics ✅

- **Daily check-in (two independent claims) ✅:** streak-row `Collect` (+2 coins, disappears) and
  boost-page `Daily check-in` (+1 coin). Claimed and recorded independently; neither proves the other.
- **Quiz ✅:** one question/visit with 2 (`True`/`False`) or 4 OCR-enumerated options. Result page
  prints `Correct answer: X`, `Your answer: Y`, and `You got +6` (wrong answers still pay) and
  updates `data/quiz_bank.json`. `Go back` can raise `YOU CAN NOW REDEEM!`.
- **Browse-and-wait ✅:** opens a page with a right-edge timer chip (`x ≈ 0.97 · width`, red `Ns`
  pill → green check). `wait_for_timer_chip` polls until digits vanish (`15 s` catalogue bound in
  `specs/tasks.yaml`; timer starts during load, measured `12s → 1s → check` in ~6 s); a page with no
  chip returns `absent`. **`Explore sponsored items` ✅** opens the coin store (`Use coins for
  discounts`, `Disc:` / `Applied` tiles, right-edge chip) — a recognised browse destination.
- **`Browse recently viewed items` ✅ observed / ⬜ inferred old cause / ❓ old launcher (supervised
  capture, 2026-11-25 ~17:10 EST, issue #116):** on a settled inline coin page (committed frame
  `tests/data/flows/recently_viewed_issue_116_entry.png`) the row's own `GO` centre was
  `(1018.5, 1470)`; tapping that current box opened the app's `Recently viewed` list
  (`Recently viewed`, `Stack Coins, Save More!`, `History` / `Cart` tabs, two-column product cards)
  ✅. The same right-edge dwell chip appeared at `x ≈ 0.97 · width` and counted
  `14s → 13s → 10s → 4s → 3s → 2s → 1s` before vanishing about 15.6 s after the tap ✅
  (`recently_viewed_issue_116_destination.png`, `…_destination_cleared.png`). There is **no `N/M`
  badge or round counter** on the row or destination ✅. After the chip cleared, the shortcut route
  returned to the coin page; the balance moved `107 → 108` and the row was gone from both the inline
  coin page and the populated `Coins boost` list ✅ (`recently_viewed_issue_116_row_gone.png`). The
  server then rotated `View Super discounts` into that slot ✅. Completion is land-and-dwell-then-
  return; the executor's decisive signal is the row disappearing from a complete populated list
  after a cleared chip. The manual observation also saw the `+1`, but the executor does not read the
  balance, so rotation remains a residual risk ❓. A foreground loss after `GO` is explicitly a
  failed attempt, never `row_gone` completion (#116 recovery guard).
  The earlier `[1020,1644]` dispatch is **best explained** by a stale roster box read before the
  reflow ⬜; the old run retained no post-tap PNG or foreground-package record, and its tap point
  matched the returned inline `GO`, so whether that tap hit the row and the app left anyway remains
  ❓. Today's capture proves what a settled tap does; it does not retroactively prove the old
  transition. The destination page is still `unknown` to the surface classifier and is accepted only
  after the chip appears within the arrival bound, not from the destination header alone. The
  catalogue poll bound is `20 s` (above the measured 15.6 s clear), never a fixed sleep. Provenance
  for the committed frames is in `tests/data/flows/recently_viewed_issue_116_observation.json`.
- **`Check in to win Shopping credits` ✅ observed / destination and return (2026-12-01/02, issue #198):** the row opens a `World Tour Go` event landing (`For big prizes check in daily!`, `Sorry, this event is currently invite-only. Keep an eye out for invites!`, one `Play more` control and an 11–13 s countdown), not a shopping-credit or product page. The landing is identified structurally (invite-only copy + a title above it + one primary control), never by the banner name alone. The visit is a known destination reached by the row's own legitimate `GO`, so it is not an unexpected screen; the executor returns through the measured shortcut route afterwards. On 2026-12-02 run `20261202T100653Z` the coin was credited even though the task had been recorded `task_unverified`: seconds later the same run's reader recorded `task_skipped key=shopping_credits_checkin reason=already claimed`, and observation 9 shows the row `action:null, claimed:true`. The post-attempt sheet is therefore the deciding surface: a row read as claimed settles the task as `row_claimed` and records the completion; a row still offering a live `GO` is the discriminating case and keeps the task failed and claimable. The recorded frames are `tests/data/flows/invite_only_event_issue_198.png` and `tests/data/flows/shopping_credits_checkin_issue_198_claimed.png`; provenance is in `tests/data/flows/world_tour_go_issue_198_observation.json`.
- **`Visit the page via coins shortcut` ✅ observed / ❓ completion source (2026-11-24 13:00 EST,
  issue #130):** the row sits below the first screenful, so its title OCRs on two lines:
  `Visit the page via coins` / `shortcut`, subtitle `Unlock a daily surprise`, reward `+1`, `GO`, no
  badge ✅. Tapping `GO` did **not** open the coin page and did not credit: it opened Android's
  `Create shortcut` sheet (`Once you've created a shortcut, find it on your home screen. Tap it to
  enter`, `Got it`, `Create shortcut`) while the balance stayed `87` and the row stayed visible ✅.
  `Got it` closed the sheet without a credit ✅. `Create shortcut` led to the launcher's
  `Add to home screen` step; after adding the `Coins` shortcut, the first shortcut URI fired from the
  app still left the balance at `87` and the row present ✅. Launching the created `Coins` shortcut
  from the home screen, then reloading the coin page, showed balance `87 → 88` and the row gone ✅.
  The exact instant of the credit (home launch versus the later reload) was not bracketed, so
  whether a launcher launch is strictly required rather than a delayed URI is ❓. The executor now
  owns the measured path (#158): it accepts the sheet's explicit `Create shortcut` control, confirms
  the launcher's `Add to home screen`, reuses an item when the `Shortcut has existed` toast says one
  is already pinned, fires that item's own persisted intent
  (`SHORTCUT_LAUNCH_DEEP_LINK`, with `from=shortcut` / `shortcutId=coinsPromotion`), waits for the
  launched coin page to settle, polls for the readable `+1`, and only reloads the page once if the
  first read cannot see it. A launcher frame after the dispatch gets the bounded return route;
  if the app is still on a launcher/unknown surface, or no longer foreground, after that recovery,
  it is a foreground loss, never completion. Other off-coin-page app surfaces are reported as a
  return or balance-read failure. Cleanup runs
  `adb shell cmd shortcut clear-shortcuts com.alibaba.aliexpresshd`.
  Android exposes no per-pin adb delete, so this is package-wide: it also drops the app's ordinary
  long-press shortcuts (Search, Cart, Orders, Account), which the app republishes on its next
  launch. The operator-facing detail says so; it is a deliberate platform limitation, not a
  targeted delete. Sanitized #130 evidence is in `tests/data/flows/shortcut_visit_issue_130.json`.

  The first live run after #160 (`20261127T140626Z`) did none of that successfully: the boost list
  was still flinging when the settled-search row was tapped, so no `Create shortcut` sheet appeared;
  the pre-read route accepted the stale boost sheet as the coin page, so both balance reads were
  `None`; the pinned intent was never fired. Frames show the tap at `(1009,1528)` on a row that the
  next frame had carried above the fold, followed by the boost sheet and the coin-page skeleton, not
  the shortcut dialog. The executor now searches with a gentler swipe and waits for a stable frame,
  re-resolves the row immediately before the tap, brackets the balance on a *changed* (fresh) coin
  page, and fails with the step that was not observed (`balance_unreadable_before`,
  `row_not_settled`, `shortcut_sheet_absent`, `balance_unreadable_after`) instead of `None -> None`.
  Live acceptance then passed in run `20261127T145922Z`: the task recorded `balance_delta`
  `151 -> 152`, created and removed the shortcut item, the next roster observation removed
  `Visit the page via coins`, and `AdcActivity` was resumed at the end. The run's own balance shots
  bracket the whole night at `147 -> 152`. Sanitized evidence is in
  `tests/data/flows/shortcut_visit_issue_158_round2.json`.
- **Launcher items ✅:** adding earns the task row and a widget visit rendered `Collect`/inline rows
  in session 2. The `Visit the page via coins shortcut` row is a separate numbered family: its
  observed credit followed a launcher launch, so #158 now creates, uses and removes that one item
  instead of leaving the row for the operator (#130). The `Add & start using our widget` row remains
  without an executor, but a run now fires the captured widget click intent once, after the shortcut
  and before the first roster read (#205). The fire is additive and non-fatal: it is not a recovery
  route, it never installs a widget or changes the home screen, and a failure leaves the run on the
  shortcut route. Live run `20261203T153623Z` recorded one `widget_link_fired` event and its first
  post-fire boost read showed the widget row already claimed (no action). That run has no pre-fire
  read and later aborted on an unrelated launcher/unknown surface, so the claim is not proof that the
  visit credited it. A manual probe rendered the widget layout's `Collect` control and inline rows ✅.
  Whether any widget visit ever credits the row remains ❓.

### 5b. Flows walked end to end

- **`Learn to save money with Coins Credits` ❓ (issue #159):** not offered in any of the coin-page
  or `Coins boost` samples taken on 2026-11-26 (§4e). The historical 2026-11-20 note that an
  explainer page with the same timer chip paid +1 retained no frame, so the destination, dwell
  chip, reward, badge/counter, return route and timing are all ❓. The catalogue row and
  `browse_wait` mapping remain; after the configured complete-night threshold it is reported
  `not_offered`/dormant instead of keeping every night open, and a sighting resumes it (#161). It
  is not removed to make a night complete.
- **`Browse surprise items` ✅ (2026-11-22):** two rounds of three distinct products (`N/2` row,
  `N/3` counter). Tapping a tile opens `AIProductDetailActivity` (`Item 1/n`, `Add to cart` /
  `Buy now` — **never tapped**); **BACK** increments the counter per **distinct product**, not per
  tap ([`01-recon-findings.md`](01-recon-findings.md) §7c). On 2026-11-29 the page OCR merged the
  counter and the review link into `Item 1/6Review I Color`; the detail-page marker now accepts a
  digit immediately followed by a word, so the page's legitimate `Add to cart` banner is exempt
  again instead of aborting the run (#183). The counter is re-read until it stops
  changing within a bounded deadline, because a credit can arrive in more than one increment; a
  tile that leaves it unchanged is inert and the round fails `progress_unchanged` rather than being
  recorded. Scrolling for unseen products moves the header and pill off-screen; the
  executor recognises the same two-column card set it already read, not generic discount copy, and
  restores the top before reading the counter (#100). Product photographs are store-listing
  screenshots, so OCR can read a small `Add To Cart` inside a merchant's image (measured frame on
  2026-11-25). That caption is not page chrome or a card action: the guard pairs it with the card's
  image band, the executor skips that card and records `tile_skipped_dangerous`, and a caption
  outside every card's photo still aborts as `dangerous_control` (#139). A product detail page is a
  legitimate destination, not a task surface: its real sticky-bar `Add to cart` / `Buy now` controls
  are withheld and the executor leaves with BACK instead of aborting the night. A tile that follows
  the app's own navigation into the general recommendation feed (card titles and prices, but no
  surprise header or counter) is a lost surface; the executor re-enters through the measured
  shortcut/boost route, bounded, before tapping another tile. The report names product-page retreats
  separately from a `dangerous_control` abort (#187). At `3/3`, `Mission
  Completed` stays >10 s until tapped; `Next round` appears on non-final rounds at ~(597, 1240) ⬜.
  Final round paid +1
  (43 → 44) and removed the row (intermediate-round payout ⬜). The header and `N/3` pill can paint
  while every product card is still a skeleton (measured 2026-11-24 in the `0/2` case), so a
  tile-less first read is settled before the grid is called empty; each round's first frame is
  retained under `shots/surprise-items-round-<n>-grid.*` (#115). The counter-proven round is recorded
  immediately; when the returned row badge (`N/2`) is readable it is re-read after a short dwell
  and a non-advancing badge fails `progress_unchanged`, but an absent row leaves the counter as the
  evidence. Until
  #63 settles cross-round reset ❓, `surprise.py` tries per-round distinctness first and falls back
  once to whole-task exclusion. On 2026-11-27 (run `20261127T140626Z`) BACK returned to the
  headerless scrolled grid; the label-based return check did not recognise it, and the post-failure
  shortcut reload produced the grey skeleton then the coin page with the row still at `1/2`. The
  executor now accepts a structurally valid scrolled return, restores its top and proves the
  surprise header before reading the counter, with the shortcut/boost route as the fallback (#164).
- **`Turn on notifications` / `Enable notifications` ✅ (#228, 2026-12-04 layout):** the older
  behaviour paid +1 on 2026-11-20 with no dialog and `POST_NOTIFICATION: ignore` unchanged. On the
  2026-12-04 restyled row the credit now requires the permission, and run `20261205T015450Z`
  ended `task_unverified` / `no_change` after 110.4 s. The captured post-`GO` frame
  ([`tests/data/flows/notifications_issue_228_app_prompt.png`](../tests/data/flows/notifications_issue_228_app_prompt.png))
  shows why: the row opened the app's own half-screen pre-prompt (`Don't miss out on coins` /
  `Enable push notifications to collect your coins daily`), not the Android
  `POST_NOTIFICATIONS` dialog. Its visible CTA is clipped behind the navigation bar and opens
  the app-info settings page; the real `Enable all notifications` node is present in the view tree
  with zero bounds. There is therefore no measured on-screen grant control to tap on this variant.
  **The executor uses the documented `adb shell pm grant com.alibaba.aliexpresshd
  android.permission.POST_NOTIFICATIONS` route** for that dead end (and only when the probe says the
  permission is still denied), never a guessed tap and never the OS settings switch. It then
  forces a fresh shortcut re-entry and requires the coins row to be gone/claimed; the probe alone
  is supporting evidence, not completion. Measured live ordering at `2026-12-05T02:05Z`: the grant
  moved `dumpsys package` from `POST_NOTIFICATIONS: granted=false` to `granted=true`; the app was
  then re-entered through the coins page, showed `Now you're all set!`, cleared the row and moved
  the balance `343 -> 348 (+5)`. Revoking the permission afterwards did not re-offer that day's
  row, so the re-entry is what the app uses to re-read the grant. The app therefore re-reads the
  permission on page entry. If the grant command fails or the probe still reads `ignore`, the run records the
  named non-retryable `notification_grant_unavailable` cause; the row is not retried and consumes
  no attempt for the night. The legacy destinations still work: immediate credit, the old
  `Receive timely notifications` pre-prompt, the runtime dialog (`Allow` / `Don't allow`), and OS
  settings redirect (`routed_to_settings`, stops without toggling).
- **`Search for what you love` ✅ (2026-11-25, issue #142):** the row starts at `0/2`; its `GO`
  opens a landing with a search field, an account-specific `Search history` section and a
  server-rendered `Discover more` grid ✅. Landing alone does not advance the badge ✅.
- **A category card is not a submitted search ✅.** The search field's grey placeholder already read
  `OPPO` in the pre-tap frame (`frame-004` at 17:07:43.869; the tap followed at 17:07:44.417), and the
  landing was still on screen with the same field text at 17:07:46.071; run `20261125T170508Z` waited
  out its 3 s transition bound, recorded `transition_not_observed`, and the row stayed `0/2` ✅.
  Whether the card is inert or the tap was lost while the page was still loading images is ❓; this
  supersedes the 2026-11-24 recon note that a category tap advanced the row.
- **A real search does advance the row ✅.** The measured sequence is: tap the field (keyboard
  appears), type a benign query (`wireless phone`) through `input text`, then submit with the IME
  enter action. The field shows the query and suggestions; enter dismisses the keyboard and starts
  the search. The page was blank/skeleton for several seconds before product cards painted ✅.
  The results surface keeps the query in the field and paints product cards with `200 sold 4.9`,
  `C$32.99`, `Disc:` and `Applied` copy ✅. Returning to the coin page moved the row
  `0/2 → 1/2` and the balance `104 → 105` ✅.
- **The counter is the task, not one search ✅.** Live run `20261125T175208Z` resumed at `1/2`,
  typed `phone case`, submitted it, and returned to a populated boost list where the row was gone
  (the app removes it at `2/2`); the run recorded `progress_complete` from the row's disappearance ✅.
  The run's balance moved `105 → 107 (+2)` across the final search round and a shopping-credits
  check-in; the earlier manual search isolated the search task's `+1` (`104 → 105`) ✅, while the
  final round's own `+1` is inferred from the `+2` total and the `+1` row contract ⬜.
- **Verification is the results surface, never the landing ✅.** `search.py` counts a round only
  after `is_search_results` sees the submitted query plus a product price; a landing that remains on
  screen is `results_not_reached` and is not recorded. It tries the IME enter action first (observed
  live ✅) and one bounded retry on the field's own search control (implemented and unit-tested, not
  exercised live ⬜), then fails honestly ✅. No product, cart or buy control is tapped ✅.
- **The easiest return is the shortcut route ✅.** Two BACKs from the landing still exit to the home
  feed (docs/07 §1), so every round returns through the measured shortcut route.
- **Open questions:** whether repeating the same query counts as a second round ❓ (the executor
  uses two different benign queries), and whether a landing variant without `Search history` keeps
  the field in the same band ⬜ (the field is derived from the first heading and capped by a frame
  fraction). The reviewed results fixture is
  [`tests/data/flows/search_results_issue_142.png`](../tests/data/flows/search_results_issue_142.png).
- **`View Super discounts` ✅ (2026-11-24 00:35 EST, run `20261124T053441Z`):** a timed view task.
  The row reads `View Super discounts`, subtitle `Check out this page for 15 seconds`, `GO`, and
  `+1`; there is no purchase step. The `GO` opens a destination page; the live run read the
  right-edge chip as `14s` then `13s` before it vanished, and the coin balance moved
  `worth C$0.97 → C$0.98` (boost header `66 → 67`) — **the reward is +1 ✅**. The row was still
  visible on the verifier's first boost read moments after the chip cleared, then gone on the next
  load. The executor now re-enters the list once when the first verification read is still
  unchanged, and judges that settled read; the original run predates that guard, so it recorded
  `no_change` despite the coin having paid and is not quoted as a `row_gone` completion. The row
  sits directly above the mini-app shortcut strip
  (`Merge Boss`, `Play & Earn`, `Prize Land`), which is **not** its subtitle; the 2026-11-24
  roster refused it as `game_play_and_earn` only because the strip was absorbed upward. The exact
  destination page marker, the full countdown-to-check transition and whether the row repeats are
  ❓; do not infer them from the tiles below the row.
- **`View Super discounts` is a three-round row ✅ (2026-12-04, #221).** The operator's `Earn more`
  screen showed `View Super discounts (0/3)`, and the same day's reviewed sheet frame carries a
  timed browse row at `0/3` (`tests/data/flows/earn_more_coins_issue_220_sheet_top.png`). Three
  supervised 15 s visits on the same day advanced the badge `0/3 → 1/3 → 2/3` and then removed the
  row; the balance moved `288 → 293 → 298 → 303` (+5 per round). The catalogue now allows
  `max_per_run: 3`, and the browse executor verifies each round from the row's own badge, with the
  last round allowed to settle by the row going. A 15 s view whose badge does not advance is
  recorded as `progress_unchanged` and is a different defect, not a completion. Only the badge
  advancing, the row going, or a claimed row settles a round.

### 5b.1 The dangerous-control scan is scoped by place, not spelling ✅ (#217)

The safety guard scans **every captured frame while a task is running**. A
`dangerous_control` match is one caption-sized OCR line whose whole normalised text is a
buy/checkout/cart/redeem action from `DANGEROUS_WORDS`, optionally followed by a bounded price or
count (`Buy now C$12.99`, `Add to cart (2)`); a wrapped two-line caption is recovered from its row,
while the same vocabulary inside a sentence stays copy. The scan does not require exact equality to
the spelling alone: the whole line must start with an action caption and the remainder must be a
price/count, so a suffixed or wrapped real button is still a match.

The app draws a **fixed bottom navigation** (`Home · Shop · BUY · Cart · Account`) on the home feed
and other app pages. Its centre `BUY` pill is chrome on every page, not a control on the task
surface, so the guard excludes the navigation band from the scan. The band is derived from the frame
itself, never a stored pixel row: nav-like labels below `0.80` of the frame height are clustered by
baseline using the median candidate label height, after rejecting labels much taller than that
median, and the bottom-most cluster must contain at least three distinct tab labels from that set,
span at least half the frame width, and be no taller than `0.06` of the frame height. The band is
that row extended by half its height on each side, so a stray `Home` or `Shop` in the content above
neither disables the band nor widens it. A control whose centre falls inside the band is excluded; a
frame that only shows the word `BUY`, or too few tab labels to prove a navigation row, keeps it
live. This is a place rule, not `if setting > 0` gating and not "ignore `BUY` everywhere": a
content-area `Buy Now`, `Buy now C$12.99`, wrapped `Place` / `Order`, or `Add to cart` on an
unrecognised page still aborts. On a recognised product detail page the existing withhold-and-retreat
behaviour is unchanged, and the product-photograph imagery exemption (#139) is untouched.

An abort is self-evidencing. Its detail quotes the matched span, its vertical centre in pixels and
as a fraction of the frame, and whether it was inside or outside the derived navigation band (or
that no band was detected), so an operator can tell chrome from a content control without opening
the frames.

Evidence: run `20261204T132528Z` aborted at 651.7 s of a 1200 s budget after claiming +17 coins,
because the home feed's nav `BUY` tab was read as a purchase control while `Browse recently viewed
items` ran ✅ (the recognised product-page retreats in the same run worked ✅). The abort frame is
committed as `tests/data/states/home_feed_nav_buy_20261204.png` with its measured OCR sidecar
(`.json`); the operator search text and notification badge are masked and the frame is full
1200×2000, with the status bar and navigation bar retained. `tests/test_issue_217_nav_buy.py` proves
the nav tab no longer aborts, a content-area `Buy Now` on the same frame still does, the detail
names the span/position/band, and the band scales to a second geometry. Live device re-confirmation
was **not** taken for #217 (the nightly container was stopped and no run/tap was issued) ⬜.

### 5c. Daily reset boundary ✅

The daily task reset is **00:00 device-local** ✅, bracketed by three `--dry-run` passes on the
same coin page on the night of 2026-11-23/24 (issue #111):

| local (EST) | `daily_checkin` | plan |
|---|---|---|
| 23:25 | allowed, then `task_skipped` `daily limit` | `steps: []` |
| 23:45 | allowed, then `task_skipped` `daily limit` | `steps: []` |
| 00:05 | allowed, **no skip** | `steps: ["Daily coins"]` |

Before the roll, the planner still recognises `daily_checkin` as allowed, but daily state marks it
at its limit and the plan is empty. At 00:05 the fresh day plans `Daily coins`. The 23:45 and 00:05
readings place the cut at device-local midnight, not 03:00 or 03:30.

This supersedes the recon-era "Pacific midnight?" hypothesis: a Pacific-midnight reset would land at
03:00 EST, outside the 23:45 → 00:05 bracket. The boundary follows the device's own local day.

Evidence: `/home/alex/aecoins-reset/20261123T234509-0500.log`, run `20261124T042511Z` (23:25 EST),
run `20261124T044513Z` (23:45 EST), and run `20261124T050459Z` (00:05 EST). The tablet showed `11:25`
at 23:25 EST and its timezone was EST (`UTC-05:00`, `America/Toronto`). The former 03:10 probe is
retired; this bracketing settles the reset hour.

The page itself does **not** necessarily reset at that boundary ✅. On 2026-11-28 the app was left on
the coins surface overnight: the pre-run frame still showed `152 coins`, `Explore sponsored items
6/6`, `Browse surprise items 2/2` and claimed checkmarks, while `daily-2026-11-28.json` was empty
(`completions: {}`, `run_count: 0`). A later refresh in the same run showed the quiz available, so the
server reset the task day but the untouched foreground page kept yesterday's badges. The runner
therefore forces and proves its own reload on the first run of a local day (#178); a stale coins page
is still a coins page and cannot be recognised from surface classification alone. The live
confirmation on a real day boundary is still ⬜; the frame-level behaviour is covered by
`tests/test_issue_178_day_boundary.py`.

## 6. Interstitials seen ✅

| interstitial | trigger | exit |
|---|---|---|
| `Welcome gifts` | sometimes on cold start | drawn ✕ at ~(600, 1652), no OCR text |
| `YOU CAN NOW REDEEM!` | after a task pays credit (quiz → `Go back`) | no OCR close; **BACK** exits (2nd BACK exits app) |
| `Coins boost` empty state | `Earn more` after cold-start intent | back arrow / warm re-entry (§4b) |
| `Mission Completed` | 3rd distinct product in surprise items | **tap the overlay** (>10 s without auto-dismiss) |

## 7. Run flow on the app

`FirstActivity` (~10 s warm-up) → signed-in guard → start normalisation (#168) → first-run-of-day
reload (#178, only when the pre-reset frame was already a coins page; a dirty start that
normalisation reset skips it, #210) → `balance-before` → shortcut deep link → additive widget visit
once (#205) → popup
sweep → `Earn more` (warm re-entry on `empty_boost`) → enumerate the sampled roster → select the
next row (`sign_in` first) → `DispatchGate` → executor → positive verification → reset/re-read/retry
once on a retryable failure (#168) → roster diff → return to coins page → `balance-after` → night
decision → report.

Daily sign-ins are one task category behind that same gate, not a separate phase before it. The
full run-level and per-task state machines, every recovery edge, the complete failure table and
the measured timing are in [`09-task-flow.md`](09-task-flow.md). See
[`07-navigation-map.md`](07-navigation-map.md) for screen markers and transitions.

## 8. Still unknown

| question | why it matters | how to settle it |
|---|---|---|
| Why were inline task rows absent on some loads? ❓ | informs the "nothing available" branch | observe across a daily reset boundary |
| Exact dwell per browse task ❓ | confirms `15 s` in `specs/tasks.yaml` stays generous (chip is authoritative) | time one sponsored-items visit |
| Does surprise-items distinctness reset between rounds? ❓ | resolves the fallback branch in `surprise.py` | #63: start at `0/2`, open same product in both rounds |
| Quiz result & notification denial frames ❓ | completes `tests/data/flows/` fixtures | capture before rows are claimed |
| Whether the quiz question set is finite ❓ | question-bank hit rate | observe `data/quiz_bank.json` growth |
| Which step credits `Visit the page via coins shortcut`? ⬜ | the observed +1 followed a home-screen shortcut launch, while a plain URI fired after creating the shortcut did not credit immediately; #158 fires the shortcut's own persisted launcher intent, and the live run `20261127T145922Z` bracketed the task at `151 -> 152` with the row gone (exact instant between the intent and the first page read still not isolated) | repeat with frame timestamps around the launcher intent if the exact instant matters (#130, #158) |
| When is `Learn to save money with Coins Credits` offered? ❓ | it was absent from 15 full reads on 2026-11-26 while the catalogue still called it claimable; the destination, timer and reward are unverified (§4e) | sample another day/window and check whether the account completed it before the daily-state era; do not remove the catalogue row just to close a night (#159) |
| Is the 2026-11-29 layout staged per account, and does the old `Coins boost` sheet still reach some accounts? ❓ | both headers are accepted, but only one account was measured; a per-account split would explain why the rename looked abrupt | run on another account/device or watch the same account across a rollout and record the header in `run.json` (#183) |
| Do the inline summary rows ever carry a real `GO`? ❓ | the measured summary is entry-only; a variant with an action would change whether inline is dispatchable | capture the inline page on a day with unclaimed rows and a freshly reloaded account (#183) |
| Does the synthesised widget visit ever credit `Add & start using our widget`? ❓ | it decides whether `coins_widget` can stop being `no executor`; the 2026-12-03 live run fired the visit and the first post-fire read showed the row claimed, but there was no pre-fire baseline and the run aborted on an unrelated surface, so a visit alone is not proof | repeat the once-per-run visit on a day the row is offered, reading the row before and after the fire, and check for a claimed badge or a balance change (#205) |
