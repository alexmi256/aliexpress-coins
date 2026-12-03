# 02 — Architecture

## The shape of the problem

The device is a black-box GUI with no API contract, no accessibility tree on the coins surface, and
popups that arrive without warning. The collector is a **perception → decision → action → verify**
loop wrapped in safety guards, daily state, and structured reporting.

```text
  adb screencap ─▶ RapidOCR ─▶ Snapshot (image + TextBox[] + geometry)     perception/
                                         │
                                         ▼
              SafetyGuard ─▶ route / discovery ─▶ DispatchGate (policy)     runner/, tasks/
                                         │
                                         ▼
              Controller (clamp, jitter, dry-run) ─▶ PopupDismisser         control/
                                         │
                                         ▼
              executors (signin, browse, search, quiz, surprise, shortcut, notifications) tasks/
                                         │
                                         ▼
              DailyStateStore + RunReport + Apprise / webhook / ntfy        runner/
```

## Modules (`src/aliexpress_coins/`)

| layer | modules | responsibility |
|---|---|---|
| transport | `transport.py` | shared `AdbRunner` protocol and `SubprocessAdbRunner` |
| perception | `perception/{capture,ocr,snapshot,geometry,layout,matching,templates,state,waits,scroll,artifacts,errors}.py` | screencap, RapidOCR, frame geometry profiles, row grouping, fuzzy matching, scaled templates, screen classification, waits, search-scrolling, artifact sidecars |
| control | `control/{device,controller,popups,errors}.py` | typed adb input (`AdbInputDevice`), clamped/jittered/dry-run `Controller`, layered popup dismissal (`PopupDismisser`, `specs/popups.yaml`) |
| tasks | `tasks/{catalogue,dispatch,surface,discovery,signin,browse,search,quiz,quiz_bank,surprise,shortcut,notifications,errors}.py` | Pydantic task policy (`specs/tasks.yaml`), sealed `DispatchGate`, surface routing & roster observation, and the seven task executors + `data/quiz_bank.json` |
| runner | `runner/{config,device,engine,safety,failures,state,lock,report,notify,recording,levels,schedule,timezone,errors}.py` | env config, device hygiene & routes (`AdbDevice`), nightly walk (`engine`), `SafetyGuard`, failure taxonomy, atomic daily state, exclusive `run.lock`, reports, per-attempt failure recordings, notifications, scheduler, timezone check |
| entry & tools | `cli.py`, `doctor.py`, `tools/capture_frames.py` | `version`, `doctor`, `idle`, `run` (`--once` / `--schedule`, `--dry-run`); developer fixture capture |

Runtime specs and data live beside the package: `specs/` (`tasks.yaml`, `popups.yaml`, `flows.yaml`),
`assets/templates/` (popup close glyphs), and `data/quiz_bank.json` (learning quiz bank).

Dependencies point one way (`tasks/` never imports `runner/`). Tests substitute two seams —
`AdbRunner` (`tests/support/adb.py`) and `Snapshotter` (`tests/support/frames.py`) — beneath two
autouse guards in `tests/conftest.py` that forbid real sockets and process spawns.

## Invariants

1. **No raw coordinate taps** outside a profile-calibrated popup fallback guarded by an OCR anchor.
2. **Popup sweep after every navigation**, because modals are invisible to `uiautomator`.
3. **Single dispatch gate:** `DispatchGate` checks the deny list before any executor sees a row and
   mints a sealed `TaskAuthorization` token. OCR provenance can narrow both allow and deny only
   for an attested subtitle span duplicated in a neighbour: that span is contaminated and ignored.
   Provenance never hides an unattested denial — a field the context cannot attest is still
   displayed text, and the deny list runs on it.
4. **Structural abort guard:** `SafetyGuard` inspects every frame for `dangerous_control`,
   `balance_decreased`, and three identical `unexpected_screen` sightings; `RunAborted` propagates
   through executors and cleanup, and the guard disarms after the first abort.
5. **Positive verification:** a task completes only when the screen proves it (balance delta,
   progress badge, completed control, or row gone from a complete surface).
6. **Atomic state, exclusive lock, always-written report:** `state/daily-<date>.json` writes
   atomically, `state/run.lock` serialises runs sharing a state dir, and `runs/<UTC timestamp>/`
   (`summary.md`, `run.json`, `run.jsonl`, `roster.jsonl`, `shots/`, `failures/`) is written on
   every path.

## Data flow of one night

The executable state machine, every recovery edge, the per-task machines and the measured timing
are in [`09-task-flow.md`](09-task-flow.md). This is the short version:

```text
acquire run.lock → timezone check → hygiene (wake, keyguard check, portrait lock, stayon)
  → warm start FirstActivity (~10 s settle) → signed-in guard → start normalisation (#168)
  → first-run-of-day forced reload (#178, only when the pre-reset frame was already a coins page;
    a dirty start that normalisation reset skips it, #210) → read balance-before [shots/balance-before.{png,json}]
  → shortcut deep link → additive widget visit once (#205) → popup sweep
  → open the boost sheet ("Earn more"; `Coins boost` or `Earn more coins`; one warm re-entry if
    empty_boost) → enumerate roster (scrolled, sampled; inline fallback if the sheet cannot open)
  → select next row by category cost/key/title (sign_in first)
  → DispatchGate → budget/daily-limit check → executor
  → executor (failure frames observed inside the safety seam) → verify on screen
  → reset/re-read/retry once on a retryable failure (#168) → roster diff / rotation sample
  → failed/aborted attempt? write failures/<key>-attempt-<n>-<timestamp>/ (pinned frames + sidecar)
  → return to coins page → read balance-after → restore device settings
  → write run.json + summary.md → night decision → prune old runs → notify → release run.lock
```

Daily sign-ins are the `sign_in` task category, selected first and authorized by the same
`DispatchGate` as every other row; they are not a phase before the gate. The diagrams in
[`09-task-flow.md`](09-task-flow.md) §1 cite the exact lines.

### Roster order and selection

A roster describes a frame, so `roster.jsonl` and the roster block in `run.json` keep the reading
order discovery found. That order is **not stable by design**: rows rotate in place, and the
scroll-and-collect work grows and reorders the visible set. Nothing may select a task by its index or
assume that the row below a card is the same task on the next run. Geometry may still attach a
control to the row whose vertical position it occupies (#107); identity is always the OCR text and
the catalogue key, never the position.

The nightly walk chooses its next row with
[`_next_entry()`](../src/aliexpress_coins/runner/engine.py), which sorts eligible rows by an explicit
cost rule rather than reading order:

1. **Category cost**, cheapest and most reliable first: `sign_in`, `quiz`, `browse`, `item_tap`,
   `browse_wait`, `notification` (then the not-yet-dispatched `shortcut`/`widget`). A one-tap
   check-in is claimed before a 15-second dwell or an OS notification dialog, so an early budget
   stop costs the least valuable work.
2. **Catalogue key**, so the same family is ordered the same way on every run.
3. **Case-folded title and subtitle**, only to break a tie when OCR enumerated two rows for one
   family.

The dry-run roster signature and boost-arrival task signature sort their row-content fields before
comparison, so a pure reorder is not mistaken for unfinished rendering. This does not reorder the
roster written to `roster.jsonl` or `run.json`.

Because the sheet rotates between loads, the walk also keeps a union of every readable read, keyed
by catalogue key (normalised title for a refused row). A row seen earlier remains a candidate until
daily state, the blacklist or a settled/blocked outcome removes it, so a later frame cannot make it
vanish from the plan. Completion needs two consecutive reads that agree, and the engine spends one
fresh re-open per pass to obtain the second; a different read spends another pass instead of being
silently accepted (#149). A family that no read saw is kept as *unread* while the evidence is still
ambiguous, so the roster stays incomplete and the day open. Once the cross-day evidence file records
`AECOINS_FAMILY_DORMANCY_DAYS` (default 7, floor 3) consecutive complete days without a sighting,
the family is reported as `not_offered` (dormant) with its streak and sample count instead: it stops
blocking completion and remains visible in the report and day state. The ordinary nightly read
still catches a return, and a dormant family also gets one explicit extra sample every
`AECOINS_FAMILY_RETRY_DAYS`; a single sighting clears the dormancy. A family
already completed to today's daily limit is named as already claimed rather than unseen (#161).
A repeatable family that completed a round today but is absent from a complete, bottomed-out
enumeration is named as `no_more_rounds_families`: the day's limit is what the sheet actually
offered, not the static `max_per_run`, and the night may close. The same absence from a partial read
stays `unread_families` and keeps the night open. A family the sheet still offered with a live `GO`
that the walk did not claim is reported separately as `offered_unclaimed_families`, because that is
a real failure rather than a withdrawal (#181). A pass that lost a surface or had unreadable rows is
never absence evidence, so it stays `unread_families` and keeps the night open (#161).

Repeated failures are handled by the pass and attempt bounds (`_needs_another_pass`,
`_blacklist_task`), not by moving a row around in the sort. The pass bound follows progress, not a
fixed count (#141): a sweep that dispatches a row or reveals new dispatchable rows earns another
sweep, and two consecutive idle sweeps end the walk. `AECOINS_MAX_PASSES` is the absolute ceiling
and a backstop for a surface that keeps changing without progress. When a budget, pass or attempt
bound ends the walk while allowed rows remain, those rows are written to `summary.md`/`run.json`
under `Skipped` with the bound as the reason (`run budget`, `pass budget`, or `blacklisted after N
attempts`) instead of claiming that no dispatchable row remains.

## Geometry independence

The reference profile is `c9b8f88670e295b5` (`1200×2000 @ 240 dpi, sdk 35, portrait`; raw
measurements in [`01-recon-findings.md`](01-recon-findings.md) §7b, portability limits in
[`06-runbook.md`](06-runbook.md) §14). The perception layer derives layout from the frame:

1. **No stored pixels:** enforced by `tests/test_geometry_constants.py`.
2. **Proportional tolerances:** row pairing uses `2.25 × median(box height)`, not a fixed pixel gap.
3. **Search-based scrolling:** swipe a fraction of content height, re-capture, stop on match or
   stability.
4. **Scale-aware templates:** close-button glyphs scale from frame width (with vertical fallback).
5. **Profile-keyed calibration:** last-resort popup fallbacks are keyed by `doctor`'s profile id;
   missing calibration reports `popup_unclosable` instead of guessing.

Architecture decisions are recorded in [`adr/`](adr/README.md).

## Not built / descoped

- The older `coins_shortcut` (add-a-shortcut) and `coins_widget` (add-a-widget) setup families
  still have **no executor** and are skipped as `no executor`. The separate
  `coins_shortcut_visit` family does have an executor (`tasks/shortcut.py`); it creates, uses and
  removes the launcher item (`runner/engine.py:643-659`; `specs/tasks.yaml:206-242`).
- The widget route is not a fallback or recovery route. The captured widget visit is fired
  additively once per run after the first shortcut and before the first roster read (#205); it
  installs nothing and a failure leaves the run on the shortcut route
  (`runner/engine.py:1072-1107`; `07-navigation-map.md:20-22`).
- An HTTP/API-first spike (#9; see [`adr/0001`](adr/0001-drive-the-ui-not-the-api.md)).
